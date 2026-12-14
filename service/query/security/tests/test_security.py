"""安防平台自检（纯 assert，不连网、不连库）。

仓库无 pytest，用 `python -m service.query.security.tests.test_security` 跑。
覆盖：签名串逐行/稳定、时间归一、分页、名称解析（0/多命中报错）、total 键、
错误码映射、产物文件名 ASCII、实例选择（单/多/未指定）、能力与 handler 一一对应。
"""

from __future__ import annotations

import asyncio
import json
from collections import namedtuple
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from config.settings import settings
from service.query.security import client, config, http, media, signing, vision
import service.query.security.capabilities as caps

_FakeInst = namedtuple('_FakeInst', 'name')

_SETTING_DEFAULTS = {
  'SECURITY_INSTANCES': '',
  'SECURITY_INSTANCES_FILE': '',
  'SECURITY_BASE_URL': '',
  'SECURITY_APP_KEY': '',
  'SECURITY_APP_SECRET': '',
  'SECURITY_TIMEOUT': 15,
  'SECURITY_VERIFY_TLS': False,
}


@contextmanager
def _settings(**overrides):
  """临时覆盖 settings 上的安防相关字段，退出即还原。"""
  values = dict(_SETTING_DEFAULTS)
  values.update(overrides)
  with ExitStack() as stack:
    for key, value in values.items():
      stack.enter_context(patch.object(settings, key, value))
    yield


def _one_instance(name='平湖A1', base='https://h/artemis'):
  return json.dumps(
    [{'name': name, 'base_url': base, 'app_key': 'k', 'app_secret': 's'}]
  )


# ---- 签名 -----------------------------------------------------------------

def test_signature():
  path = '/artemis/api/acs/v2/door/events'
  sts = signing.build_string_to_sign('POST', path, 'myak', 'mynonce', '1700000000000')
  expected = (
    'POST\n'
    '*/*\n'
    'application/json\n'
    'x-ca-key:myak\n'
    'x-ca-nonce:mynonce\n'
    'x-ca-timestamp:1700000000000\n'
    + path
  )
  assert sts == expected, sts
  assert not sts.endswith('\n'), '待签串末尾不能多一个换行'

  kw = dict(ak='myak', now_ms=1700000000000, nonce='n1')
  h1 = signing.build_signed_headers('POST', path, b'{}', sk='s1', **kw)
  h2 = signing.build_signed_headers('POST', path, b'{}', sk='s1', **kw)
  assert h1['x-ca-signature'] == h2['x-ca-signature'], '同输入签名应稳定'
  h3 = signing.build_signed_headers('POST', path, b'{}', sk='s2', **kw)
  assert h1['x-ca-signature'] != h3['x-ca-signature'], '换 secret 签名应不同'
  assert h1['x-ca-timestamp'] == '1700000000000'
  assert h1['x-ca-nonce'] == 'n1'
  assert h1['x-ca-signature-headers'] == 'x-ca-key,x-ca-nonce,x-ca-timestamp'
  assert {'Accept', 'Content-Type', 'x-ca-key', 'x-ca-signature'} <= set(h1)


def test_build_path():
  assert signing.build_path('/x') == '/x'
  # key 排序、不 URL-encode
  assert signing.build_path('/x', {'b': 2, 'a': 1}) == '/x?a=1&b=2'
  assert signing.build_path('/x', {'flag': True, 'skip': None}) == '/x?flag=true'


# ---- 时间 / 分页 -----------------------------------------------------------

def test_window():
  start, end = client._window({'start_time': '2026-12-01', 'end_time': '2026-12-01'})
  assert start.endswith('T00:00:00+08:00'), start
  assert end.endswith('T23:59:59+08:00'), end

  start, end = client._window({
    'start_time': '2026-12-01T10:00:00+00:00',
    'end_time': '2026-12-01T12:00:00+00:00',
  })
  assert start.endswith('T18:00:00+08:00'), start
  assert end.endswith('T20:00:00+08:00'), end

  start, _ = client._window({})
  assert start.endswith('T00:00:00+08:00'), start  # 缺省今天 00:00

  try:
    client._window({'start_time': '2026-12-02', 'end_time': '2026-12-01'})
    raise AssertionError('开始晚于结束应报错')
  except client.SecurityError as e:
    assert '晚于' in str(e), e


def test_page():
  assert client._page({}) == (1, 20)
  assert client._page({'page_no': '2', 'page_size': '500'}) == (2, 500)
  assert client._page({'page_no': '0'}) == (1, 20)  # 下界钳 1

  for bad in ({'page_size': '1001'}, {'page_no': 'x'}):
    try:
      client._page(bad)
      raise AssertionError(f'应报错：{bad}')
    except client.SecurityError:
      pass


# ---- 响应摘取 ---------------------------------------------------------------

def test_records_total():
  assert client._records([{'a': 1}, 2], 'list') == [{'a': 1}]
  assert client._records({'list': [{'x': 1}]}, 'list') == [{'x': 1}]
  assert client._records({'data': {'list': [{'y': 2}]}}, 'list') == [{'y': 2}]
  assert client._records({'rows': [{'z': 3}]}, 'list') == [{'z': 3}]
  assert client._records({}, 'list') == []

  assert client._total({'total': '53'}, []) == 53
  assert client._total({'pageCounts': '12'}, []) == 12
  assert client._total({'totalCount': 7}, []) == 7
  assert client._total({}, [{'a': 1}, {'a': 2}]) == 2
  assert client._total({'total': 'x'}, [{'a': 1}]) == 1  # 不可转 → 回退 len


def test_rec_id_name():
  assert client._rec_id({'indexCode': 'abc'}) == 'abc'
  assert client._rec_id({'doorIndexCode': 'd1'}) == 'd1'
  assert client._rec_id({}) is None
  assert client._rec_name({'name': '东门'}) == '东门'
  assert client._rec_name({'cameraName': 'A1'}) == 'A1'
  assert client._rec_name({}) == ''


def test_norm():
  assert client._norm(' 东门 ') == '东门'
  assert client._norm('Ａ１ 东门') == 'a1东门'  # NFKC + 去空格 + 小写
  # config.normalize 额外去后缀
  assert config.normalize('平湖A1园区') == '平湖a1'
  assert config.normalize('平湖 A1 分部') == '平湖a1'


def test_online_flag():
  assert client._online_flag({'online': 1}) is True
  assert client._online_flag({'online': True}) is True
  assert client._online_flag({'onlineStatus': '在线'}) is True
  assert client._online_flag({'isOnline': False}) is False
  assert client._online_flag({'status': '0'}) is False
  assert client._online_flag({}) is False


# ---- 名称解析（不猜）-------------------------------------------------------

def _resolve_with(data, name='东门'):
  inst = _FakeInst(name='平湖A1')
  path = '/api/resource/v2/door/search'

  async def fake_post(_inst, _path, _body=None):
    return data

  async def go():
    with patch.object(http, 'post', fake_post):
      return await client._resolve_one(inst, path, 'name', name, '门禁点')

  return asyncio.run(go())


def test_resolve_one():
  rec = _resolve_with({'list': [
    {'name': '东门', 'indexCode': 'd1'},
    {'name': '西门', 'indexCode': 'd2'},
  ]})
  assert rec['indexCode'] == 'd1', '唯一精确命中'

  rec = _resolve_with({'list': [{'name': 'X东门', 'indexCode': 'd9'}]})
  assert rec['indexCode'] == 'd9', '无精确但仅一条 → 回退'

  try:
    _resolve_with({'list': []})
    raise AssertionError('0 命中应报错')
  except client.SecurityError as e:
    assert '未找到' in str(e), e

  try:
    _resolve_with({'list': [
      {'name': '东门', 'indexCode': 'a'},
      {'name': '东门', 'indexCode': 'b'},
    ]})
    raise AssertionError('多命中应报错')
  except client.SecurityError as e:
    assert '多个候选' in str(e), e


# ---- 实例选择 ---------------------------------------------------------------

def test_config_resolve():
  with _settings(SECURITY_INSTANCES=_one_instance()):
    assert config.resolve(None).name == '平湖A1'
    assert config.resolve('平湖A1园区').name == '平湖A1'
    assert config.instance_names() == ('平湖A1',)
    try:
      config.resolve('不存在')
      raise AssertionError('未知园区应报错')
    except config.SecurityConfigError as e:
      assert '未找到' in str(e), e

  two = json.dumps([
    {'name': '平湖A1', 'base_url': 'https://a/artemis', 'app_key': 'k', 'app_secret': 's'},
    {'name': '平湖B1', 'base_url': 'https://b/artemis', 'app_key': 'k2', 'app_secret': 's2'},
  ])
  with _settings(SECURITY_INSTANCES=two):
    try:
      config.resolve(None)
      raise AssertionError('多实例未指定应报错')
    except config.SecurityConfigError as e:
      assert '平湖A1' in str(e) and '平湖B1' in str(e), e
    assert config.resolve('平湖B1').base_url.endswith('/b/artemis')

  with _settings(SECURITY_INSTANCES=''):
    try:
      config.resolve(None)
      raise AssertionError('无实例应报错')
    except config.SecurityConfigError as e:
      assert '未配置' in str(e), e


# ---- 能力与参数注入 ---------------------------------------------------------

def test_capabilities():
  ids = [c.id for c in caps.CAPABILITIES]
  assert len(ids) == len(set(ids)), '能力 id 不能重复'
  assert set(ids) == set(client._HANDLERS), '每个能力都要有 handler'

  base = {'k': 'v'}
  with patch.object(caps, '_MULTI', False):
    params = caps._params(base)
    assert 'instance' not in params and 'page_no' in params
    assert 'instance' not in caps._enums()
    assert 'page_no' not in caps._params(base, paged=False)

  with patch.object(caps, '_MULTI', True), \
       patch.object(caps, '_INSTANCES', ('平湖A1', '平湖B1')):
    assert 'instance' in caps._params(base)
    assert caps._enums()['instance'] == ('平湖A1', '平湖B1')


# ---- 错误码 / 媒体 / 视觉 ---------------------------------------------------

def test_error_message():
  msg = http._error_message({'code': '0x02401003', 'msg': 'bad'}, 400)
  assert '签名' in msg, msg
  msg = http._error_message({'code': '0x00072001'}, 200)
  assert '缺少必填参数' in msg, msg


def test_media_vision():
  assert media._slug('东门') == 'camera', '中文名清洗后回退 camera'
  assert media._slug('') == 'camera'
  assert media._slug('A1-East_2') == 'A1-East_2'
  try:
    asyncio.run(vision.analyze(b'', 'q'))
    raise AssertionError('空图应报错')
  except http.SecurityError as e:
    assert '为空' in str(e), e


def test_unknown_capability():
  with _settings(SECURITY_INSTANCES=_one_instance()):
    try:
      asyncio.run(client.call('security.nope', {}))
      raise AssertionError('未知能力应报错')
    except client.SecurityError as e:
      assert '未知' in str(e), e

  two = json.dumps([
    {'name': '平湖A1', 'base_url': 'https://a/artemis', 'app_key': 'k', 'app_secret': 's'},
    {'name': '平湖B1', 'base_url': 'https://b/artemis', 'app_key': 'k2', 'app_secret': 's2'},
  ])
  with _settings(SECURITY_INSTANCES=two):
    try:
      asyncio.run(client.call('security.query_orgs', {}))
      raise AssertionError('多实例未指定应报错')
    except client.SecurityError as e:
      assert '指定' in str(e), e


def main():
  tests = [
    test_signature,
    test_build_path,
    test_window,
    test_page,
    test_records_total,
    test_rec_id_name,
    test_norm,
    test_online_flag,
    test_resolve_one,
    test_config_resolve,
    test_capabilities,
    test_error_message,
    test_media_vision,
    test_unknown_capability,
  ]
  for test in tests:
    test()
    print(f'ok  {test.__name__}')
  print(f'\n全部通过（{len(tests)} 项）')


if __name__ == '__main__':
  main()
