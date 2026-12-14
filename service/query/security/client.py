"""安防平台统一调用客户端：实例选择 + 名称解析 + 参数归一 + 分发到 L1/L2/L3。

共用口径（详见 docs/features/security-hikvision-integration.md）：
- **每园区独立实例**：先 `config.resolve(params.pop('instance'))` 拿到该园区的
  base_url + AK/SK，之后这次调用所有请求都在**同一个园区内**完成；同一接口在某园区
  404 时报「该园区未授权」，**不跨园区重试**（凭据与授权各自独立）。
- **名称解析「不猜」**：门/人/监控点/区域名称先解析到唯一对象；0 命中报错并列候选，
  多命中列候选让模型细化，绝不默认挑一个（对齐 dcim_meta 的 `_resolve_space_guid`）。
- **时间归一**：接受 `YYYY-MM-DD`（整天）或 ISO8601，统一 `+08:00`；默认今天 00:00 ~ 现在。
- **统一返回**：列表能力回 `records/total/total_page/page_no/page_size/instance`，并回显
  已解析的筛选项（如 `resolved_door`）；`total` 键落在 tools_factory 的 `_TOTAL_KEYS`。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from service.query.security import config, endpoints, http, media, vision
from service.query.security.http import SecurityError

logger = logging.getLogger(__name__)

_TZ = timezone(timedelta(hours=8))
_DATE_ONLY = re.compile(r'^\d{4}-\d{2}-\d{2}$')

# 分析沙箱按 AGENT_ANALYSIS_PAGE_SIZE(500) 拉全量；这里只做防呆上限，不回钳到 20
_PAGE_MAX = 1000
_SCAN_PAGE_SIZE = 100   # 名称解析逐页扫描的页大小
_SCAN_MAX_PAGES = 40    # 名称解析最多扫 4000 条（监控点 1824 / 人员 895 都覆盖）

# 海康响应里记录 id / 名称的候选键（不同接口字段名不一致，按顺序取第一个非空）
_ID_KEYS = (
  'indexCode', 'doorIndexCode', 'cameraIndexCode', 'personId',
  'regionIndexCode', 'orgIndexCode', 'svrIndexCode', 'deviceIndexCode',
)
_NAME_KEYS = (
  'name', 'doorName', 'cameraName', 'personName', 'orgName',
  'regionName', 'srcName', 'acsDeviceName', 'deviceName',
)
_ONLINE_KEYS = ('online', 'isOnline', 'onlineStatus', 'status')
_TRUTHY = ('1', 'true', 'yes', 'y', 'on', '在线', '是')
_FALSY = ('0', 'false', 'no', 'n', 'off', '离线', '否', '')


def _truthy(value) -> bool:
  return str(value).strip().lower() in _TRUTHY


def _int(params: dict, key: str, default: int) -> int:
  raw = params.pop(key, '')
  if raw in (None, ''):
    return default
  try:
    return int(str(raw).strip())
  except ValueError as e:
    raise SecurityError(f'参数 {key} 应为整数，收到「{raw}」') from e


def _page(params: dict) -> tuple[int, int]:
  page_no = max(1, _int(params, 'page_no', 1))
  page_size = _int(params, 'page_size', 20)
  if page_size < 1:
    page_size = 20
  if page_size > _PAGE_MAX:
    raise SecurityError(f'page_size 过大（最多 {_PAGE_MAX}），请分页或走 analysis_load')
  return page_no, page_size


def _parse_time(raw: str) -> tuple[datetime, bool]:
  """把日期/ISO 串解析成带 +08:00 的 datetime；第二项表示是否「只有日期」。"""
  text = (raw or '').strip().replace('/', '-').replace('Z', '+00:00')
  date_only = _DATE_ONLY.fullmatch(text) is not None
  try:
    dt = datetime.fromisoformat(text)
  except ValueError as e:
    raise SecurityError(
      f'时间格式无法解析：「{raw}」（支持 YYYY-MM-DD 或 ISO8601）'
    ) from e
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=_TZ)
  else:
    dt = dt.astimezone(_TZ)
  return dt, date_only


def _window(params: dict) -> tuple[str, str]:
  """归一 start_time/end_time；缺省今天 00:00 ~ 现在；只给日期的 end 取当天 23:59:59。"""
  now = datetime.now(_TZ)
  start_raw = (params.pop('start_time', '') or '').strip()
  end_raw = (params.pop('end_time', '') or '').strip()
  if start_raw:
    start, _ = _parse_time(start_raw)
  else:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
  if end_raw:
    end, end_date_only = _parse_time(end_raw)
    if end_date_only:
      end = end.replace(hour=23, minute=59, second=59)
  else:
    end = now
  if start > end:
    raise SecurityError(
      f'开始时间({start.isoformat()})晚于结束时间({end.isoformat()})，请检查'
    )
  return start.isoformat(timespec='seconds'), end.isoformat(timespec='seconds')


def _pick(rec: dict, keys: tuple[str, ...]):
  for key in keys:
    value = rec.get(key)
    if value not in (None, ''):
      return value
  return None


def _rec_id(rec: dict):
  return _pick(rec, _ID_KEYS)


def _rec_name(rec: dict) -> str:
  value = _pick(rec, _NAME_KEYS)
  return '' if value is None else str(value)


def _norm(name: str) -> str:
  text = unicodedata.normalize('NFKC', name or '')
  return ''.join(text.split()).lower()


def _records(data, key: str) -> list[dict]:
  """从响应 data 里摘记录列表（顶层数组 / key / 常见包裹 / 嵌套一层 data）。"""
  if isinstance(data, list):
    return [x for x in data if isinstance(x, dict)]
  if not isinstance(data, dict):
    return []
  direct = data.get(key)
  if isinstance(direct, list):
    return [x for x in direct if isinstance(x, dict)]
  for alt in ('list', 'records', 'rows', 'data'):
    value = data.get(alt)
    if isinstance(value, list):
      return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
      inner = _records(value, key)
      if inner:
        return inner
  return []


def _total(data, records: list[dict]) -> int:
  if isinstance(data, dict):
    for key in ('total', 'totalCount', 'pageCounts', 'count'):
      value = data.get(key)
      if value is not None:
        try:
          return int(value)
        except (TypeError, ValueError):
          continue
  return len(records)


def _list_result(data, key, page_no, page_size, inst, extra=None) -> dict:
  records = _records(data, key)
  total = _total(data, records)
  out = {
    'records': records,
    'total': total,
    'total_page': (total + page_size - 1) // page_size if page_size else 1,
    'page_no': page_no,
    'page_size': page_size,
    'instance': inst.name,
  }
  if extra:
    out.update(extra)
  return out


async def _scan(inst, path: str, name_field: str, name: str) -> list[dict]:
  """按名称关键词逐页扫描，直到扫完或达上限（服务端若不支持按名筛则靠这里本地过滤）。"""
  collected: list[dict] = []
  total = None
  for page in range(1, _SCAN_MAX_PAGES + 1):
    body: dict = {'pageNo': page, 'pageSize': _SCAN_PAGE_SIZE}
    if name_field and name:
      body[name_field] = name
    data = await http.post(inst, path, body)
    recs = _records(data, 'list')
    if not recs:
      break
    collected.extend(recs)
    if total is None:
      total = _total(data, recs)
    if len(recs) < _SCAN_PAGE_SIZE:
      break
    if total is not None and len(collected) >= total:
      break
  return collected


async def _resolve_one(inst, path: str, name_field: str, name: str, label: str) -> dict:
  """名称 → 唯一对象；0/多命中报错并列候选，不猜。"""
  records = await _scan(inst, path, name_field, name)
  target = _norm(name)
  exact = [r for r in records if _norm(_rec_name(r)) == target]
  if len(exact) == 1:
    return exact[0]
  if not exact and len(records) == 1:
    return records[0]
  if not records:
    raise SecurityError(f'未找到{label}「{name}」（园区 {inst.name}）')
  candidates = exact if exact else records
  names = '、'.join(_rec_name(r) or str(_rec_id(r) or '?') for r in candidates[:10])
  raise SecurityError(
    f'{label}「{name}」匹配到多个候选，请写更精确的名称（园区 {inst.name}）：{names}'
  )


def _online_flag(rec: dict) -> bool:
  for key in _ONLINE_KEYS:
    if key in rec:
      value = rec[key]
      if isinstance(value, bool):
        return value
      text = str(value).strip().lower()
      if text in _TRUTHY:
        return True
      if text in _FALSY:
        return False
      return bool(value)
  return False


async def _online_map(inst) -> dict[str, bool]:
  """拉门禁设备在线状态（按 indexCode → 在线布尔）。"""
  out: dict[str, bool] = {}
  for page in range(1, 11):
    data = await http.post(inst, endpoints.ONLINE_ACS_PATH, {'pageNo': page, 'pageSize': 500})
    recs = _records(data, 'list')
    if not recs:
      break
    for rec in recs:
      rid = _rec_id(rec)
      if rid is not None:
        out[str(rid)] = _online_flag(rec)
    total = _total(data, recs)
    if len(recs) < 500 or (total and page * 500 >= total):
      break
  return out


# ---- 各能力 handler -------------------------------------------------------

async def _query_door_events(inst, params: dict) -> dict:
  start, end = _window(params)
  page_no, page_size = _page(params)
  door = (params.pop('door', '') or '').strip()
  person_name = (params.pop('person_name', '') or '').strip()
  event_type = (params.pop('event_type', '') or '').strip()
  body: dict = {'startTime': start, 'endTime': end, 'pageNo': page_no, 'pageSize': page_size}
  extra: dict = {'start_time': start, 'end_time': end}
  if door:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_doors'].path, 'name', door, '门禁点',
    )
    body['doorIndexCodes'] = [_rec_id(rec)]
    extra['resolved_door'] = _rec_name(rec)
  if person_name:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_persons'].path, 'personName',
      person_name, '人员',
    )
    body['personIds'] = [_rec_id(rec)]
    extra['resolved_person'] = _rec_name(rec)
  if event_type:
    if event_type.isdigit():
      body['eventTypes'] = [int(event_type)]
    else:
      body['eventName'] = event_type
    extra['event_filter'] = event_type
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_door_events'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _query_elevator_events(inst, params: dict) -> dict:
  start, end = _window(params)
  page_no, page_size = _page(params)
  person_name = (params.pop('person_name', '') or '').strip()
  body: dict = {'startTime': start, 'endTime': end, 'pageNo': page_no, 'pageSize': page_size}
  extra: dict = {'start_time': start, 'end_time': end}
  if person_name:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_persons'].path, 'personName',
      person_name, '人员',
    )
    body['personIds'] = [_rec_id(rec)]
    extra['resolved_person'] = _rec_name(rec)
  data = await http.post(
    inst, endpoints.ENDPOINTS['security.query_elevator_events'].path, body,
  )
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _query_doors(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  page_no, page_size = _page(params)
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['name'] = keyword
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_doors'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_acs_devices(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  with_online = _truthy(params.pop('with_online', ''))
  page_no, page_size = _page(params)
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['name'] = keyword
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_acs_devices'].path, body)
  result = _list_result(data, 'list', page_no, page_size, inst)
  if with_online:
    status = await _online_map(inst)
    for rec in result['records']:
      rid = _rec_id(rec)
      online = bool(status.get(str(rid))) if rid is not None else False
      rec['online'] = online
      rec['online_status'] = '在线' if online else '离线'
  return result


async def _query_persons(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  org = (params.pop('org', '') or '').strip()
  page_no, page_size = _page(params)
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['personName'] = keyword
  extra: dict = {}
  if org:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_orgs'].path, 'orgName', org, '组织',
    )
    body['orgIndexCode'] = _rec_id(rec)
    extra['resolved_org'] = _rec_name(rec)
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_persons'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _query_orgs(inst, params: dict) -> dict:
  page_no, page_size = _page(params)
  data = await http.post(
    inst, endpoints.ENDPOINTS['security.query_orgs'].path,
    {'pageNo': page_no, 'pageSize': page_size},
  )
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_regions(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  page_no, page_size = _page(params)
  body: dict = {
    'pageNo': page_no, 'pageSize': page_size, 'resourceType': 'region',
  }
  if keyword:
    body['name'] = keyword
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_regions'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst)


async def _query_cameras(inst, params: dict) -> dict:
  keyword = (params.pop('keyword', '') or '').strip()
  region = (params.pop('region', '') or '').strip()
  page_no, page_size = _page(params)
  body: dict = {'pageNo': page_no, 'pageSize': page_size}
  if keyword:
    body['name'] = keyword
  extra: dict = {}
  if region:
    rec = await _resolve_one(
      inst, endpoints.ENDPOINTS['security.query_regions'].path, 'name', region, '区域',
    )
    body['regionIndexCode'] = _rec_id(rec)
    extra['resolved_region'] = _rec_name(rec)
  data = await http.post(inst, endpoints.ENDPOINTS['security.query_cameras'].path, body)
  return _list_result(data, 'list', page_no, page_size, inst, extra)


async def _resolve_camera(inst, params: dict) -> dict:
  camera = (params.pop('camera', '') or '').strip()
  if not camera:
    raise SecurityError('请提供监控点名称（camera）')
  return await _resolve_one(
    inst, endpoints.ENDPOINTS['security.query_cameras'].path, 'name', camera, '监控点',
  )


async def _get_camera_preview_url(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  protocol = (params.pop('protocol', '') or '').strip() or 'rtsp'
  if protocol not in ('rtsp', 'rtmp', 'hls'):
    raise SecurityError(f'不支持的取流协议「{protocol}」（可选 rtsp/rtmp/hls）')
  body = {
    'cameraIndexCode': _rec_id(rec),
    'streamType': 0,
    'protocol': protocol,
    'transmode': 1,
    'expand': 'streamform=rtp',
  }
  data = await http.post(inst, endpoints.PREVIEW_PATH, body)
  url = data.get('url') or data.get('data') or ''
  if not url:
    raise SecurityError('取流接口未返回播放地址（检查监控点是否在线/平台授权）')
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'protocol': protocol,
    'url': url,
    'instance': inst.name,
  }


async def _capture_camera_snapshot(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  raw, artifact = await media.capture(inst, _rec_id(rec), _rec_name(rec))
  logger.info('security 抓拍 %s/%s -> %s', inst.name, _rec_name(rec), artifact['name'])
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'artifacts': [artifact],
    'note': '已抓拍一张当前画面。要展示给用户时用一行 <file url name/> 输出。',
  }


async def _analyze_camera_snapshot(inst, params: dict) -> dict:
  rec = await _resolve_camera(inst, params)
  question = (params.pop('question', '') or '').strip() or '请描述画面里的内容。'
  raw, artifact = await media.capture(inst, _rec_id(rec), _rec_name(rec))
  answer = await vision.analyze(raw, question)
  return {
    'camera': _rec_name(rec),
    'camera_id': _rec_id(rec),
    'instance': inst.name,
    'question': question,
    'answer': answer,
    'artifacts': [artifact],
    'note': '结论基于本次抓拍的静态画面；需要给用户看图时用一行 <file url name/> 输出。',
  }


_HANDLERS = {
  'security.query_door_events': _query_door_events,
  'security.query_elevator_events': _query_elevator_events,
  'security.query_doors': _query_doors,
  'security.query_acs_devices': _query_acs_devices,
  'security.query_persons': _query_persons,
  'security.query_orgs': _query_orgs,
  'security.query_regions': _query_regions,
  'security.query_cameras': _query_cameras,
  'security.get_camera_preview_url': _get_camera_preview_url,
  'security.capture_camera_snapshot': _capture_camera_snapshot,
  'security.analyze_camera_snapshot': _analyze_camera_snapshot,
}


async def call(
  capability_id: str,
  params: dict | None = None,
  *,
  on_behalf_of: str | None = None,
) -> dict:
  """执行一次安防能力调用；入口先解析园区实例，再分发到具体 handler。

  Args:
    capability_id: 能力 id（见 capabilities.py）。
    params: 调用参数（snake_case）；空值先剔除。
    on_behalf_of: 代表哪个用户发起（本期 AK/SK 是应用级，暂不参与鉴权）。

  Raises:
    SecurityError: 配置/参数/名称解析/后端调用任一失败。
  """
  _ = on_behalf_of
  clean = {
    k: v for k, v in (params or {}).items()
    if v not in (None, '', []) and not (isinstance(v, str) and not v.strip())
  }
  try:
    inst = config.resolve(clean.pop('instance', None))
  except config.SecurityConfigError as e:
    raise SecurityError(str(e)) from e

  handler = _HANDLERS.get(capability_id)
  if handler is None:
    raise SecurityError(f'未知的安防能力：{capability_id}')
  return await handler(inst, clean)
