"""Read-only training requests with bounded account reauthentication.

The login contract is configuration, not inferred from the mgmt platform.
One client represents one account. Never share it between user identities.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit

import httpx


class TrainingError(Exception):
    """Sanitized error safe for task status output."""


class TrainingNoCourses(TrainingError):
    """Explicitly incomplete upstream training record."""


class TrainingNoLearners(TrainingError):
    """The upstream explicitly reports no learners, rather than a failed request."""


class TrainingClient:
    def __init__(self, base_url: str, login: Callable[[], Awaitable[str]], *,
                 initial_token: str = '', auth_codes: tuple[str, ...] = ('401',),
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 30):
        self.base_url = base_url.rstrip('/')
        if urlsplit(self.base_url).scheme != 'https':
            raise TrainingError('培训 API 必须使用 HTTPS')
        self._login = login
        self._token = initial_token
        self._lock = asyncio.Lock()
        self._auth_codes = auth_codes
        self._transport = transport
        self._timeout = timeout

    async def _get_token(self, rejected: str | None = None) -> str:
        async with self._lock:
            # Concurrent requests rejected with an old token reuse the replacement.
            if self._token and (rejected is None or self._token != rejected):
                return self._token
            self._token = ''
            token = await self._login()
            if not isinstance(token, str) or not token.strip():
                raise TrainingError('培训登录响应缺少有效令牌')
            self._token = token.strip()
            return self._token

    def _expired(self, resp: httpx.Response) -> bool:
        if resp.status_code == 401:
            return True
        # 403 is permission denied; 5xx and business failures are not expiry.
        if resp.status_code != 200:
            return False
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and str(body.get('code')) in self._auth_codes

    async def get(self, path: str, params: dict | None = None):
        if not path.startswith('/training/') or '?' in path or '#' in path or '\\' in path:
            raise TrainingError('仅允许培训 API 的相对路径，查询条件请使用 params')
        if any(part in ('.', '..') or '%' in part for part in path.split('/')):
            raise TrainingError('培训 API 路径无效')
        token = await self._get_token()
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport,
                                     follow_redirects=False) as client:
            for attempt in range(2):
                try:
                    resp = await client.get(self.base_url + path, params=params,
                                            headers={'Authorization': f'Bearer {token}',
                                                     'Accept': 'application/json'})
                except httpx.RequestError:
                    raise TrainingError('培训接口网络请求失败') from None
                if self._expired(resp):
                    if attempt == 0:
                        token = await self._get_token(rejected=token)
                        continue
                    async with self._lock:
                        if self._token == token:
                            self._token = ''
                    raise TrainingError('培训令牌重新获取后仍无效，请检查账号或登录配置')
                if not resp.is_success:
                    raise TrainingError(f'培训接口 HTTP {resp.status_code}')
                try:
                    body = resp.json()
                except ValueError:
                    raise TrainingError('培训接口响应不是 JSON') from None
                if isinstance(body, dict) and body.get('code') == -1 and body.get('msg') == '计划没有包含任何课程':
                    raise TrainingNoCourses('计划没有包含任何课程')
                if isinstance(body, dict) and body.get('code') == -1 and body.get('msg') == '计划没有包含任何学员':
                    raise TrainingNoLearners('计划没有包含任何学员')
                if not isinstance(body, dict) or body.get('code') != 0:
                    raise TrainingError('培训接口返回业务错误，未触发重新登录')
                if 'data' not in body:
                    raise TrainingError('培训接口响应缺少 data 字段')
                return body['data']


async def _account_login(settings, transport=None):
    """Authenticate once, keeping management and training tokens separate."""
    mode = settings.TRAINING_AUTH_MODE
    if mode not in ('direct', 'mgmt_person'):
        raise TrainingError('培训认证模式仅支持 direct 或 mgmt_person')

    username, password = settings.TRAINING_USERNAME, settings.TRAINING_PASSWORD
    if mode == 'mgmt_person' and not username and not password:
        username = getattr(settings, 'MGMT_USERNAME', '')
        password = getattr(settings, 'MGMT_PASSWORD', '')
    endpoint = settings.TRAINING_LOGIN_URL
    if mode == 'mgmt_person' and not endpoint:
        base = getattr(settings, 'MGMT_BASE_URL', '') or 'http://192.168.88.18/center'
        endpoint = base.rstrip('/') + '/user/login/v1'

    fields = (endpoint, username,
              password, settings.TRAINING_LOGIN_USER_FIELD,
              settings.TRAINING_LOGIN_PASSWORD_FIELD, settings.TRAINING_LOGIN_TOKEN_PATH)
    if not all(fields) or settings.TRAINING_LOGIN_SUCCESS_CODE is None:
        raise TrainingError('尚未配置培训账号及已确认的登录接口协议')
    login_url = urlsplit(endpoint)
    try:
        private_http = (login_url.scheme == 'http'
                        and settings.TRAINING_ALLOW_PRIVATE_HTTP_LOGIN
                        and ipaddress.ip_address(login_url.hostname).is_private)
    except ValueError:
        private_http = False
    if (login_url.scheme != 'https' and not private_http
            or login_url.username or login_url.password or login_url.query or login_url.fragment):
        raise TrainingError('培训登录接口需 HTTPS；私网 IP 的 HTTP 登录需显式开启')
    if mode == 'mgmt_person' and not login_url.path.endswith('/user/login/v1'):
        raise TrainingError('管理平台登录路径应以 /user/login/v1 结尾')
    payload = {settings.TRAINING_LOGIN_USER_FIELD: username,
               settings.TRAINING_LOGIN_PASSWORD_FIELD: password}
    if settings.TRAINING_LOGIN_USER_FIELD == settings.TRAINING_LOGIN_PASSWORD_FIELD:
        raise TrainingError('培训登录账号字段和密码字段不能相同')
    try:
        extra = json.loads(settings.TRAINING_LOGIN_EXTRA_JSON)
    except ValueError:
        raise TrainingError('培训登录附加参数不是有效 JSON') from None
    if not isinstance(extra, dict) or set(extra) & set(payload):
        raise TrainingError('培训登录附加参数不能覆盖账号密码字段')
    payload.update(extra)
    if settings.TRAINING_LOGIN_ENCODING not in ('json', 'form'):
        raise TrainingError('培训登录编码仅支持 json 或 form')
    kwargs = {'json' if settings.TRAINING_LOGIN_ENCODING == 'json' else 'data': payload}
    try:
        async with httpx.AsyncClient(timeout=settings.TRAINING_TIMEOUT, transport=transport,
                                     follow_redirects=False, trust_env=not private_http) as client:
            resp = await client.post(endpoint, **kwargs)
        if not resp.is_success:
            raise TrainingError(f'培训登录失败（HTTP {resp.status_code}）')
        body = resp.json()
    except httpx.RequestError:
        raise TrainingError('培训登录网络请求失败') from None
    except ValueError:
        raise TrainingError('培训登录响应不是 JSON') from None
    if not isinstance(body, dict) or body.get('code') != settings.TRAINING_LOGIN_SUCCESS_CODE:
        raise TrainingError('培训账号登录失败，请检查账号、密码或验证码要求')
    data = body.get('data')
    if isinstance(data, dict) and (data.get('success') is False or data.get('requireChangePassword') is True):
        raise TrainingError('管理平台登录未完成或要求修改密码，请先在原系统处理')
    value = body
    for part in settings.TRAINING_LOGIN_TOKEN_PATH.split('.'):
        value = value.get(part) if isinstance(value, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise TrainingError('培训登录响应中未找到已配置的令牌字段')
    return endpoint, value, data, private_http


def from_settings(settings, *, transport: httpx.AsyncBaseTransport | None = None) -> TrainingClient:
    """Explicit POST login contract; configure only after checking a real login request."""
    mode = settings.TRAINING_AUTH_MODE
    if mode not in ('direct', 'mgmt_person'):
        raise TrainingError('培训认证模式仅支持 direct 或 mgmt_person')

    async def login() -> str:
        endpoint, value, data, private_http = await _account_login(settings, transport)
        if mode == 'mgmt_person':
            user = data.get('user') if isinstance(data, dict) else None
            uid = user.get('kingdeeUid') if isinstance(user, dict) else None
            if not isinstance(uid, (str, int)) or isinstance(uid, bool) or not str(uid).isdigit():
                raise TrainingError('管理平台登录响应缺少本人 kingdeeUid，无法换发培训令牌')
            exchange_url = (endpoint.removesuffix('/user/login/v1')
                            + '/user/dandang/user/token/' + quote(str(uid), safe=''))
            try:
                async with httpx.AsyncClient(timeout=settings.TRAINING_TIMEOUT, transport=transport,
                                             follow_redirects=False, trust_env=not private_http) as client:
                    resp = await client.get(exchange_url, headers={'token': value})
                if not resp.is_success:
                    raise TrainingError(f'培训令牌换发失败（HTTP {resp.status_code}）')
                exchanged = resp.json()
            except httpx.RequestError:
                raise TrainingError('培训令牌换发网络请求失败') from None
            except ValueError:
                raise TrainingError('培训令牌换发响应不是 JSON') from None
            if not isinstance(exchanged, dict) or exchanged.get('code') != 1:
                raise TrainingError('培训令牌换发失败，请检查账号的数据访问权限')
            value = exchanged.get('data')
            if not isinstance(value, str) or not value.strip():
                raise TrainingError('培训令牌换发响应缺少有效令牌')
        return value

    auth_codes = tuple(x.strip() for x in settings.TRAINING_AUTH_ERROR_CODES.split(',') if x.strip())
    if '0' in auth_codes:
        raise TrainingError('培训令牌失效码不能包含成功码 0')
    return TrainingClient(settings.TRAINING_BASE_URL, login,
                          initial_token=settings.TRAINING_API_TOKEN,
                          auth_codes=auth_codes, transport=transport,
                          timeout=settings.TRAINING_TIMEOUT)


_client: TrainingClient | None = None


async def get(path: str, params: dict | None = None):
    """Shared account client for the forthcoming weekly collector (one per worker)."""
    global _client
    if _client is None:
        from config.settings import settings
        _client = from_settings(settings)
    return await _client.get(path, params)
