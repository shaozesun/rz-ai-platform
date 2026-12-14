"""故障报告「超时工单」分析的自检（纯 Python，可直接跑）。

跑法：`python -m service.scheduled_task.report.tests.test_overdue`

**不连库、不调真模型**：`core.model_gateway` 用 sys.modules 桩替换。覆盖：

1. 接单人统计：按超时单数降序、≥2 单才入表，详情覆盖率 ≥90% 才给承办总数/超时率；
2. 详情取到但受理人为空 → 归「未标注」（≥2 单才入表）；详情根本没取到的**不**归因；
3. 进展归纳（超时单 ≤10 条全量 / >10 条按超时时长分段抽检）：可归集样本 <3 条跳过不调模型；
   ≥3 条调一次模型并解析 JSON 为 `{rows, summary}`（解析失败降级为空 dict）；
   样本数封顶 10，且各时长段轮流入选；
4. 整段 analyze 对模型异常 fail-open（summary 退空 dict、handlers 照出、available=True）。
"""

import asyncio
import sys
import types
from contextlib import contextmanager
from unittest import mock

from service.scheduled_task.report import overdue


def _stats(nos, minutes=None):
  mins = minutes if minutes is not None else [600] * len(nos)
  allrows = [
    {'ticketNo': n, 'projectName': f'故障{n}', 'equipmentType': 'UPS蓄电池',
     'occurred': '2026-10-05 10:00', 'readable': '10 小时', 'minutes': m}
    for n, m in zip(nos, mins)]
  return {'overdue': {'all': allrows, 'severe': allrows[:5]}}


def _details(rows):
  return {'rows': rows}


@contextmanager
def _fake_model(reply='', exc=None):
  """把 `core.model_gateway.model_gateway.chat` 换成桩，返回调用记录列表。"""
  calls = []

  async def chat(**kw):
    calls.append(kw)
    if exc is not None:
      raise exc
    return reply

  mod = types.ModuleType('core.model_gateway')
  mod.model_gateway = types.SimpleNamespace(chat=chat)
  with mock.patch.dict(sys.modules, {'core.model_gateway': mod}):
    yield calls


def test_handlers_count_sort_and_coverage_gate():
  """覆盖率不足（<90%）：只给超时单数，不给承办总数/超时率。"""
  stats = _stats(['T1', 'T2', 'T3', 'T4', 'T5'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'受理人': '张三'}},
    {'ticketNo': 'T2', 'fields': {'受理人': '张三'}},
    {'ticketNo': 'T3', 'fields': {'受理人': '李四'}},
    {'ticketNo': 'T4', 'fields': {'受理人': '李四'}},
    {'ticketNo': 'T5', 'fields': {'受理人': ''}},   # 取到了、但受理人空 → 未标注（仅 1 单）
  ])
  h = overdue.build_handlers(stats, details)
  assert h['overdue_n'] == 5, h
  assert h['coverage'] == 0.8 and h['annotated'] is False, h
  assert [(r['handler'], r['overdue_n'], r['total'], r['rate']) for r in h['rows']] == [
    ('张三', 2, None, None), ('李四', 2, None, None)], h['rows']


def test_handlers_annotated_gives_total_and_rate():
  """覆盖率达 90% 以上：补承办总数（该受理人全部详情单量）与超时率。"""
  stats = _stats(['T1', 'T2'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'受理人': '张三'}},
    {'ticketNo': 'T2', 'fields': {'受理人': '张三'}},
    {'ticketNo': 'T3', 'fields': {'受理人': '张三'}},   # 非超时单，只进承办总数分母
  ])
  h = overdue.build_handlers(stats, details)
  assert h['annotated'] is True and h['coverage'] == 1.0, h
  assert h['rows'] == [{'handler': '张三', 'overdue_n': 2, 'total': 3, 'rate': 66.7}], h['rows']


def test_handlers_unannotated_bucket_only_when_detail_seen():
  """详情取到但受理人空 → 归「未标注」；详情没取到的单不归因、也不进未标注。"""
  stats = _stats(['T1', 'T2', 'T3'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'受理人': ''}},
    {'ticketNo': 'T2', 'fields': {}},
    # T3 没有详情行 → 不计入未标注（那是没查，不是没填）
  ])
  h = overdue.build_handlers(stats, details)
  assert h['rows'] == [{'handler': '未标注', 'overdue_n': 2, 'total': None, 'rate': None}], h['rows']


def test_handlers_empty_overdue():
  h = overdue.build_handlers({}, {})
  assert h == {'rows': [], 'coverage': 0.0, 'annotated': False, 'overdue_n': 0}, h


def test_summarize_skips_when_samples_below_three():
  stats = _stats(['T1', 'T2'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'处置过程': '排查线路'}},
    {'ticketNo': 'T2', 'fields': {'原因分析': '电池老化'}},
  ])
  with _fake_model(exc=AssertionError('不应调用模型')) as calls:
    out = asyncio.run(overdue.summarize(stats, details))
  assert out == {} and calls == [], (out, calls)


def test_summarize_calls_model_with_three_samples():
  stats = _stats(['T1', 'T2', 'T3'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'处置过程': '排查线路', '原因分析': '接头松动', '处置总结': '已紧固'}},
    {'ticketNo': 'T2', 'fields': {'处置过程': '更换模块'}},
    {'ticketNo': 'T3', 'fields': {'原因分析': '软件告警'}},
  ])
  reply = ('{"rows":[{"工单编号":"T1","故障名称":"故障T1",'
           '"关键过程":"处置及时","超时情况":"实际处置耗时较长"}],"总结":"接线不良。"}')
  with _fake_model(reply=reply) as calls:
    out = asyncio.run(overdue.summarize(stats, details))
  assert out == {'rows': [{'ticketNo': 'T1', 'projectName': '故障T1',
                           'process': '处置及时', 'status': '实际处置耗时较长'}],
                 'summary': '接线不良。'}, out
  assert len(calls) == 1 and calls[0]['caller'] == 'breakdown_overdue', calls
  assert calls[0].get('json_mode') is True, calls


def test_parse_summary_robust():
  """JSON 解析：直接对象、代码围栏、字段别名 拖延原因→关键过程、垃圾串→空。"""
  import json
  good = json.dumps({'rows': [{'工单编号': 'T1', '故障名称': 'F1',
                              '拖延原因': '等备件', '超时情况': '等待外部支持'}],
                     '总结': '多为等备件'}, ensure_ascii=False)
  assert overdue._parse_summary(f'```json\n{good}\n```') == {
    'rows': [{'ticketNo': 'T1', 'projectName': 'F1',
              'process': '等备件', 'status': '等待外部支持'}], 'summary': '多为等备件'}
  assert overdue._parse_summary('不是 JSON') == {}
  assert overdue._parse_summary('{"rows":[],"总结":""}') == {}


def test_summarize_caps_samples_at_ten():
  """超过 10 条超时单：载荷只取前 10 单（`all` 已按时长降序）。"""
  import json
  nos = [f'T{i:02d}' for i in range(1, 13)]        # 12 单
  stats = _stats(nos)
  details = _details([{'ticketNo': n, 'fields': {'处置过程': f'处置{n}'}} for n in nos])
  with _fake_model(reply='总结：测试。') as calls:
    asyncio.run(overdue.summarize(stats, details))
  payload = json.loads(calls[0]['messages'][1]['content'])
  assert len(payload) == 10, len(payload)
  assert [s['工单编号'] for s in payload] == nos[:10], payload


def test_summarize_stratifies_across_bands():
  """9 条 >72h + 3 条 6-12h（共 12 条）：分段抽检覆盖各量级，3 条短时长全部入选。

  纯「取最长 10」会把 3 条短时长丢掉 2 条；分段轮流则各段都有人选。
  """
  import json
  long_nos = [f'L{i:02d}' for i in range(1, 10)]        # 9 条 >72h
  short_nos = ['S1', 'S2', 'S3']                        # 3 条 6-12h
  nos = long_nos + short_nos                            # `all` 按时长降序：长的在前
  minutes = [5000] * len(long_nos) + [480] * len(short_nos)
  stats = _stats(nos, minutes)
  details = _details([{'ticketNo': n, 'fields': {'处置过程': f'处置{n}'}} for n in nos])
  with _fake_model(reply='总结：测试。') as calls:
    asyncio.run(overdue.summarize(stats, details))
  got = [s['工单编号'] for s in json.loads(calls[0]['messages'][1]['content'])]
  assert len(got) == 10, len(got)
  assert all(s in got for s in short_nos), got           # 短时长段全部入选
  assert any(s in got for s in long_nos), got            # 长时长段也覆盖


def test_analyze_fail_open_on_model_error():
  stats = _stats(['T1', 'T2', 'T3'])
  details = _details([
    {'ticketNo': 'T1', 'fields': {'受理人': '张三', '处置过程': 'a'}},
    {'ticketNo': 'T2', 'fields': {'受理人': '张三', '处置过程': 'b'}},
    {'ticketNo': 'T3', 'fields': {'受理人': '李四', '处置过程': 'c'}},
  ])
  with _fake_model(exc=RuntimeError('上游超时')):
    out = asyncio.run(overdue.analyze(stats, details))
  assert out['summary'] == {} and out['available'] is True, out
  assert out['handlers']['rows'], out     # 接单人统计照出（确定性，不受模型影响）


if __name__ == '__main__':
  tests = [(name, fn) for name, fn in sorted(globals().items())
           if name.startswith('test_') and callable(fn)]
  failed = 0
  for name, fn in tests:
    try:
      fn()
      print(f'  OK    {name}')
    except AssertionError as exc:
      failed += 1
      print(f'  FAIL  {name}: {exc}')
  print(f'\n{len(tests) - failed}/{len(tests)} 通过')
  raise SystemExit(1 if failed else 0)
