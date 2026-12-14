"""海康 Artemis OpenAPI 的 AK/SK 签名（纯函数，无 IO）。

与公开示例的差异（2026-12-11 在 192.168.10.240 实测、并与 6 份官方 Postman 集合的
前置脚本逐字对齐）：

  StringToSign =
    {METHOD}\n
    {Accept = */*}\n
    {Content-Type = application/json}\n
    x-ca-key:{ak}\n
    x-ca-nonce:{nonce}\n
    x-ca-timestamp:{ts}\n
    {path}

- **没有 Content-MD5 / Date 行**（很多网关的签名方案有，海康这套没有）；
- `path` 是「网关前缀 + 接口路径」，**不含 host**（如 `/artemis/api/acs/v2/door/events`）；
- GET 时 query 要**按 key 排序**后拼进 path（服务端按排序后的串校验）；
- 待签串用 `\n` 连接，**末尾不额外加 `\n`**；
- 签名 = base64(HMAC-SHA256(secret, StringToSign))，输出标准 Base64（不是 URL-safe）。

服务端在签名错误时会在响应里回显期望的 StringToSign，可拿来排障（见 http.py）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid

ACCEPT = '*/*'
CONTENT_TYPE = 'application/json'
SIGNED_HEADERS = 'x-ca-key,x-ca-nonce,x-ca-timestamp'


def build_path(path: str, query: dict | None = None) -> str:
  """把 path 与 query 拼成待签路径（GET 用；key 按字典序，值不额外编码）。

  与官方 Postman 前置脚本一致：只排序、不 URL-encode（服务端按收到的原串校验）。
  """
  if not query:
    return path
  items = sorted((str(k), _str(v)) for k, v in query.items() if v is not None)
  return path + '?' + '&'.join(f'{k}={v}' for k, v in items)


def _str(value) -> str:
  if isinstance(value, bool):
    return 'true' if value else 'false'
  return str(value)


def build_string_to_sign(
  method: str,
  path: str,
  ak: str,
  nonce: str,
  timestamp: str,
) -> str:
  """按实测格式组装 StringToSign（body 不参与签名，故不需要 body_bytes）。"""
  return (
    f'{method.upper()}\n'
    f'{ACCEPT}\n'
    f'{CONTENT_TYPE}\n'
    f'x-ca-key:{ak}\n'
    f'x-ca-nonce:{nonce}\n'
    f'x-ca-timestamp:{timestamp}\n'
    f'{path}'
  )


def sign(string_to_sign: str, secret: str) -> str:
  """HMAC-SHA256(secret, string_to_sign) → 标准 Base64。"""
  digest = hmac.new(
    secret.encode('utf-8'),
    string_to_sign.encode('utf-8'),
    hashlib.sha256,
  ).digest()
  return base64.b64encode(digest).decode('ascii')


def build_signed_headers(
  method: str,
  path: str,
  body_bytes: bytes | None = None,
  *,
  ak: str,
  sk: str,
  now_ms: int | None = None,
  nonce: str | None = None,
) -> dict[str, str]:
  """返回一次请求要带的全部请求头（含签名）。

  body_bytes 仅为接口形态统一而保留：海康这套签名**不含** Content-MD5，body 不参与签名。
  now_ms / nonce 可注入，便于自检固定时间与随机串做逐字比对。
  """
  _ = body_bytes  # body 不参与签名
  ts = str(int(now_ms if now_ms is not None else time.time() * 1000))
  nc = nonce or str(uuid.uuid4())
  string_to_sign = build_string_to_sign(method, path, ak, nc, ts)
  return {
    'Accept': ACCEPT,
    'Content-Type': CONTENT_TYPE,
    'x-ca-key': ak,
    'x-ca-nonce': nc,
    'x-ca-timestamp': ts,
    'x-ca-signature-headers': SIGNED_HEADERS,
    'x-ca-signature': sign(string_to_sign, sk),
  }
