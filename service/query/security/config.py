"""安防平台多实例配置：每个园区/地点一套独立 base_url + AK/SK。

关键口径（用户 2026-12-11 明确）：**每个园区/地点是独立实例**，各自独立的
`base_url` / `app_key` / `app_secret` —— 平湖A1 与 平湖B1 不是同一个平台、不能共用一个
AK/SK。实例名（如「平湖A1」）就是园区/地点标签，也是 `param_enums['instance']` 的取值。

解析顺序：`SECURITY_INSTANCES`（内联 JSON）→ `SECURITY_INSTANCES_FILE`（JSON 文件）→
单套 `SECURITY_BASE_URL/APP_KEY/APP_SECRET`（名为「默认」）。

选择口径（对齐 dcim_meta `_resolve_space_guid` 的「不猜」）：
- 只配一个实例 → 自动用它（忽略空/未给）；
- 配多个而没指定 → **报错并列出可用园区**，绝不默认挑一个（串了园区就是查错数据）；
- 给了名字 → 归一后**唯一命中**才返回；0/多命中 → 报错列出候选。
"""

from __future__ import annotations

import json
import logging
import unicodedata
from pathlib import Path
from typing import NamedTuple

from config.settings import settings

logger = logging.getLogger(__name__)

# 实例名归一：去这些后缀后比对（「平湖A1园区」≡「平湖A1」）
_SUFFIXES = ('数据中心', '园区', '分部')


class SecurityConfigError(Exception):
  """安防平台实例配置/选择错误（消息面向模型，可读且带候选）。"""


class Instance(NamedTuple):
  """一个园区/地点实例（可按计划约定的顺序解包）。"""

  base_url: str
  app_key: str
  app_secret: str
  timeout: float
  verify_tls: bool
  name: str


def normalize(name: str) -> str:
  """实例名归一：NFKC + 去空格 + 去「园区/数据中心/分部」后缀，用于比对。"""
  text = unicodedata.normalize('NFKC', (name or '')).strip()
  text = ''.join(text.split())
  for suffix in _SUFFIXES:
    if text.endswith(suffix):
      text = text[: -len(suffix)]
  return text.lower()


def _load_raw() -> list[dict]:
  """读取原始实例列表（内联 JSON → 文件 → 单套）。"""
  raw = (settings.SECURITY_INSTANCES or '').strip()
  if raw:
    return _parse_json(raw, 'SECURITY_INSTANCES')

  path = (settings.SECURITY_INSTANCES_FILE or '').strip()
  if path:
    p = Path(path)
    if not p.exists():
      raise SecurityConfigError(f'SECURITY_INSTANCES_FILE 指向的文件不存在：{path}')
    try:
      text = p.read_text(encoding='utf-8')
    except OSError as e:
      raise SecurityConfigError(f'读取 SECURITY_INSTANCES_FILE 失败：{e}') from e
    return _parse_json(text, 'SECURITY_INSTANCES_FILE')

  # 单套兼容：三项齐了才组一个「默认」实例
  if settings.SECURITY_BASE_URL and settings.SECURITY_APP_KEY and settings.SECURITY_APP_SECRET:
    return [{
      'name': '默认',
      'base_url': settings.SECURITY_BASE_URL,
      'app_key': settings.SECURITY_APP_KEY,
      'app_secret': settings.SECURITY_APP_SECRET,
    }]
  return []


def _parse_json(text: str, source: str) -> list[dict]:
  try:
    data = json.loads(text)
  except ValueError as e:
    raise SecurityConfigError(f'{source} 不是合法 JSON：{e}') from e
  if not isinstance(data, list):
    raise SecurityConfigError(f'{source} 必须是 JSON 数组（每个园区一项）')
  return [x for x in data if isinstance(x, dict)]


def instances() -> list[Instance]:
  """解析并校验所有实例（缺字段的项会被跳过并记 warning）。"""
  out: list[Instance] = []
  for i, item in enumerate(_load_raw()):
    name = str(item.get('name') or '').strip()
    base_url = str(item.get('base_url') or '').strip().rstrip('/')
    app_key = str(item.get('app_key') or '').strip()
    app_secret = str(item.get('app_secret') or '').strip()
    if not (name and base_url and app_key and app_secret):
      logger.warning('security 实例 #%d 字段不全（需 name/base_url/app_key/app_secret），已跳过', i)
      continue
    out.append(Instance(
      base_url=base_url,
      app_key=app_key,
      app_secret=app_secret,
      timeout=float(item.get('timeout') or settings.SECURITY_TIMEOUT),
      verify_tls=bool(item.get('verify_tls', settings.SECURITY_VERIFY_TLS)),
      name=name,
    ))
  return out


def instance_names() -> tuple[str, ...]:
  """供 `param_enums['instance']`：实际存在的园区/地点名。"""
  return tuple(inst.name for inst in instances())


def resolve(name: str | None = None) -> Instance:
  """按名称解析到唯一实例；不猜、缺省会报错列候选。"""
  all_inst = instances()
  if not all_inst:
    raise SecurityConfigError(
      '未配置安防平台实例（需 SECURITY_INSTANCES 或 SECURITY_BASE_URL/APP_KEY/APP_SECRET）'
    )

  given = (name or '').strip()
  if not given:
    if len(all_inst) == 1:
      return all_inst[0]
    names = '、'.join(inst.name for inst in all_inst)
    raise SecurityConfigError(
      f'配置了多个园区实例，请指定 instance（园区/地点）：{names}'
    )

  target = normalize(given)
  hits = [inst for inst in all_inst if normalize(inst.name) == target]
  if len(hits) == 1:
    return hits[0]
  names = '、'.join(inst.name for inst in all_inst)
  if not hits:
    raise SecurityConfigError(f'未找到园区「{given}」，可选：{names}')
  raise SecurityConfigError(
    f'园区「{given}」有多个同名候选：{"、".join(i.name for i in hits)}；请写全名'
  )
