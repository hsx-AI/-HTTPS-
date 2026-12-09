"""HTTP client for edoc2 login and GetFolderChildren. Session cookies only; no hard-coded tokens."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests

from .config import ALLOWED_HOSTS, MonitorConfig, redact_error
from .crypto import encrypt_data

DOTNET_DATE_RE = re.compile(r'^/Date\((-?\d+)([+-]\d{4})?\)/$')


class MonitorClientError(RuntimeError):
    """Recoverable/operational failure; message must stay redacted."""


class AuthRequiredError(MonitorClientError):
    """Login cannot proceed without human challenge or credentials are wrong."""


class SessionExpiredError(MonitorClientError):
    pass


@dataclass
class FolderPage:
    folder_id: str
    folder_name: str
    name_path: str
    page_num: int
    page_size: int
    total_count: int
    file_count: int
    folder_count: int
    folders: list[dict[str, Any]]
    files: list[dict[str, Any]]
    raw_result: int


def parse_dotnet_date(value: str | None) -> str:
    """Parse /Date(ms+0800)/ to Beijing ISO; milliseconds, no double timezone shift."""
    text = (value or '').strip()
    if not text:
        return ''
    match = DOTNET_DATE_RE.match(text)
    if not match:
        return text
    millis = int(match.group(1))
    from datetime import datetime, timedelta, timezone

    beijing = timezone(timedelta(hours=8))
    return datetime.fromtimestamp(millis / 1000.0, tz=beijing).isoformat(timespec='seconds')


def _url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != 'https':
        return False
    host = (parsed.hostname or '').lower()
    return host in ALLOWED_HOSTS


class IntranetDocClient:
    def __init__(self, config: MonitorConfig, session: requests.Session | None = None):
        self.config = config
        self.session = session or requests.Session()
        self.session.headers.update({
            'User-Agent': 'NuclearQualityDashboard-IntranetDocMonitor/1.0',
            'Accept': 'application/json, text/plain, */*',
        })
        self._verify: bool | str = config.ca_bundle or True

    def close(self) -> None:
        self.session.close()

    def _sleep(self) -> None:
        if self.config.request_interval_seconds > 0:
            time.sleep(self.config.request_interval_seconds)

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        if not _url_allowed(url):
            raise MonitorClientError('请求目标不在允许的网站范围内')
        kwargs.setdefault('timeout', self.config.timeout_seconds)
        kwargs.setdefault('verify', self._verify)
        kwargs.setdefault('allow_redirects', True)
        last_error: Exception | None = None
        attempts = 1 + max(0, self.config.max_retries)
        for attempt in range(attempts):
            try:
                response = self.session.request(method, url, **kwargs)
                # Validate final URL after redirects.
                if not _url_allowed(response.url):
                    raise MonitorClientError('重定向目标不在允许的网站范围内')
                return response
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                time.sleep(min(2.0, 0.5 * (attempt + 1)))
        raise MonitorClientError(redact_error(f'网络请求失败：{last_error}'))

    def login(self) -> None:
        """POST /api/auth/login with encrypted account/password. Fail closed on captcha/2FA."""
        return_url = '/'
        login_url = f'{self.config.base_url}/api/auth/login'
        # Probe login page first to detect captcha/2FA widgets when present.
        page = self._request('GET', f'{self.config.base_url}/', allow_redirects=True)
        page_text = page.text or ''
        lowered = page_text.lower()
        # Heuristic: if the page clearly requires SMS/image captcha fields that must be filled,
        # stop — do not invent values. Empty validateCode fields are still sent as the browser does
        # when those controls are present but unused for the current account.
        requires_human = False
        if 'validatecodesms' in lowered and '必须' in page_text and '短信' in page_text:
            requires_human = True
        if requires_human:
            raise AuthRequiredError('登录页要求人工短信或验证码，已停止，不能绕过')

        form = {
            'account': encrypt_data(self.config.account),
            'password': encrypt_data(self.config.password),
            'validateCodeSms': '',
            'rememberAccount': 'false',
            'domainIp': '',
            'validateCode': '',
            'Secure': 'true',
        }
        self._sleep()
        response = self._request(
            'POST',
            login_url,
            params={'returnUrl': return_url},
            data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            allow_redirects=True,
        )
        # A bare 302 is not success; follow redirects then parse JSON body.
        content_type = (response.headers.get('Content-Type') or '').lower()
        body_text = (response.text or '').strip()
        if not body_text:
            raise AuthRequiredError('登录响应为空，未取得会话')
        if 'text/html' in content_type and body_text.lstrip().lower().startswith('<!'):
            raise AuthRequiredError('登录返回 HTML，未取得有效会话')
        try:
            payload = response.json()
        except ValueError as exc:
            # Some gateways return JSON with text/plain.
            try:
                payload = json.loads(body_text)
            except json.JSONDecodeError:
                raise AuthRequiredError('登录响应不是 JSON') from exc

        if not isinstance(payload, dict):
            raise AuthRequiredError('登录响应结构无效')
        if payload.get('Successed') is not True:
            message = str(payload.get('Message') or payload.get('message') or '登录失败')
            # Wrong password / lockout risk: stop, no retry loop at this layer.
            raise AuthRequiredError(redact_error(f'登录失败：{message}'))

        redirect_to = str(payload.get('Message') or '')
        if redirect_to:
            target = urljoin(self.config.base_url + '/', redirect_to)
            if not _url_allowed(target):
                raise AuthRequiredError('登录成功跳转目标不在允许范围内')
            self._sleep()
            self._request('GET', target, allow_redirects=True)

        if not self.session.cookies:
            raise AuthRequiredError('登录未建立 Cookie 会话')

    def get_folder_children(self, folder_id: str, page_num: int = 1) -> FolderPage:
        """POST WebCore GetFolderChildren; argsXml is URI-encoded once as the form field value."""
        endpoint = f'{self.config.base_url}/WebCore'
        # Keep an explicit sort for every page (including page 1) so pagination is stable.
        args_xml = (
            '<GetListArgs>'
            f'<PageNum>{int(page_num)}</PageNum>'
            '<SortInfoName>basic:createTime</SortInfoName>'
            '<SortDesc>true</SortDesc>'
            '</GetListArgs>'
        )
        # Browser Form Data shows argsXml still starting with %3C — URI-encode XML once.
        encoded_args = quote(args_xml, safe='')
        form = {
            'module': 'WebClient',
            'fun': 'GetFolderChildren',
            'fid': str(folder_id),
            'argsXml': encoded_args,
            'isPerson': 'false',
            'noCalcPerm': 'true',
        }
        self._sleep()
        response = self._request(
            'POST',
            endpoint,
            params={'module': 'WebClient', 'fun': 'GetFolderChildren'},
            data=form,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
        )
        body_text = (response.text or '').strip()
        if not body_text:
            raise MonitorClientError(f'目录 {folder_id} 返回空响应')
        if body_text.lstrip().lower().startswith('<!doctype') or body_text.lstrip().lower().startswith('<html'):
            raise SessionExpiredError('列目录返回登录页 HTML，会话可能已失效')
        try:
            payload = response.json()
        except ValueError:
            try:
                payload = json.loads(body_text)
            except json.JSONDecodeError as exc:
                raise MonitorClientError(f'目录 {folder_id} 响应不是 JSON') from exc

        if not isinstance(payload, dict):
            raise MonitorClientError(f'目录 {folder_id} 响应结构无效')
        result = payload.get('result')
        if result != 0:
            raise MonitorClientError(f'目录 {folder_id} 业务错误 result={result}')

        doc_list = payload.get('docListInfo') or {}
        settings = doc_list.get('Settings') or {}
        this_folder = payload.get('thisFolder') or {}
        folders = doc_list.get('FoldersInfo') or []
        files = doc_list.get('FilesInfo') or []
        if folders is None:
            folders = []
        if files is None:
            files = []
        if not isinstance(folders, list) or not isinstance(files, list):
            raise MonitorClientError(f'目录 {folder_id} 列表字段类型无效')

        try:
            page_size = int(settings.get('pageSize') or 0)
            total_count = int(settings.get('totalCount') or 0)
            file_count = int(settings.get('fileCount') or 0)
            folder_count = int(settings.get('folderCount') or 0)
            reported_page = int(settings.get('pageNum') or page_num)
        except (TypeError, ValueError) as exc:
            raise MonitorClientError(f'目录 {folder_id} 分页字段无效') from exc

        return FolderPage(
            folder_id=str(payload.get('folderId') or folder_id),
            folder_name=str(payload.get('folderName') or this_folder.get('name') or ''),
            name_path=str(this_folder.get('namePath') or ''),
            page_num=reported_page,
            page_size=page_size,
            total_count=total_count,
            file_count=file_count,
            folder_count=folder_count,
            folders=folders,
            files=files,
            raw_result=int(result),
        )

    def iter_folder_pages(self, folder_id: str) -> list[FolderPage]:
        """Fetch every page for one folder; detect duplicates and incomplete coverage."""
        first = self.get_folder_children(folder_id, page_num=1)
        pages = [first]
        page_size = first.page_size
        total = first.total_count
        if page_size <= 0 and total > 0:
            raise MonitorClientError(f'目录 {folder_id} pageSize 无效')
        if page_size <= 0:
            return pages

        expected_pages = (total + page_size - 1) // page_size if total else 1
        seen_signatures: set[tuple] = set()
        seen_signatures.add(_page_signature(first))

        for page_num in range(2, expected_pages + 1):
            page = self.get_folder_children(folder_id, page_num=page_num)
            if page.total_count != total:
                raise MonitorClientError(f'目录 {folder_id} 分页 totalCount 变化')
            if page.page_size != page_size:
                raise MonitorClientError(f'目录 {folder_id} 分页 pageSize 变化')
            sig = _page_signature(page)
            if sig in seen_signatures:
                raise MonitorClientError(f'目录 {folder_id} 出现重复页 page={page_num}')
            seen_signatures.add(sig)
            pages.append(page)

        got = sum(len(p.files) + len(p.folders) for p in pages)
        if total and got != total:
            raise MonitorClientError(f'目录 {folder_id} 条目合计 {got} 与 totalCount {total} 不一致')
        return pages


def _page_signature(page: FolderPage) -> tuple:
    folder_ids = tuple(sorted(str(item.get('id')) for item in page.folders))
    file_ids = tuple(sorted(str(item.get('id')) for item in page.files))
    return (page.page_num, folder_ids, file_ids)


def build_args_xml(page_num: int) -> str:
    return (
        '<GetListArgs>'
        f'<PageNum>{int(page_num)}</PageNum>'
        '<SortInfoName>basic:createTime</SortInfoName>'
        '<SortDesc>true</SortDesc>'
        '</GetListArgs>'
    )


def encode_args_xml_for_form(page_num: int) -> str:
    """URI-encode XML once for the argsXml form field (matches browser Form Data)."""
    return quote(build_args_xml(page_num), safe='')
