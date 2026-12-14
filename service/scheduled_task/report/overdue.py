"""故障「超时工单」分析（详情口径）：频繁超时接单人统计 + 超时单进展归纳。

两件事共用同一份超时清单（`stats['overdue']`，来自列表 `faultHandlingTime`）：
1. `build_handlers` —— 把超时单与详情里的「受理人」左连接，统计经常超时的接单人；
   纯函数、零 I/O。受理人**只在详情接口有**（列表没有该字段），故详情覆盖率不足时
   不臆造超时率，只列超时单数。
2. `summarize` —— 一次模型调用，逐单归纳超时单的故障进展（处置过程/原因分析/处置总结），
   **超时单 ≤ 10 条全量、> 10 条按超时时长分段抽检（覆盖各量级，最多 10 单）**，
   输出结构化 `{rows, summary}`（逐单：关键过程 / 是否闭环 + 一句总结），供渲染成表。

形态照 `impact.py`/`risks.py`：整段失败一律 fail-open（返回空/不可用），绝不让报告失败。
"""

import bisect
import json
import logging

from service.scheduled_task.report.common import _pct

logger = logging.getLogger(__name__)

HANDLER_MIN_N = 2          # 经常超时：超时单数 ≥ 2 才入表
COVERAGE_THRESHOLD = 0.9   # 详情覆盖率 ≥ 90% 才给「承办总数 / 超时率」
MIN_SUMMARY_SAMPLES = 3    # 可归集进展的详情 < 3 条 → 跳过 AI
_SUMMARY_FIELD_MAX = 800   # 单条故障进展截断
_SUMMARY_BUDGET = 24000    # 汇总载荷总字符预算（物理上限）
_SUMMARY_MAX_TICKETS = 10  # 超时单 ≤ 10 全量分析；> 10 按超时时长分段抽检，最多 10 单
# 分段边界（分钟）：6-12h / 12-24h / 24-48h / 48-72h / >72h，首段自超时阈值 6h 起
_STRATA_MIN = (720, 1440, 2880, 4320)

_UNANNOTATED = '未标注'


def _overdue_list(stats: dict) -> list[dict]:
  return list((stats or {}).get('overdue', {}).get('all') or [])


def _detail_rows(details: dict) -> list[dict]:
  return [r for r in ((details or {}).get('rows') or []) if not r.get('error')]


def _handler_of(details: dict) -> dict[str, str]:
  """ticketNo → 受理人（仅详情取到且受理人非空的行）。"""
  out = {}
  for row in _detail_rows(details):
    no = str(row.get('ticketNo') or '').strip()
    handler = str((row.get('fields') or {}).get('受理人') or '').strip()
    if no and handler:
      out[no] = handler
  return out


def _detail_ticket_nos(details: dict) -> set[str]:
  return {str(r.get('ticketNo') or '').strip() for r in _detail_rows(details)
          if str(r.get('ticketNo') or '').strip()}


def _detail_counts(details: dict) -> dict[str, int]:
  """受理人 → 其全部详情单量（算超时率的分母）。"""
  counts: dict[str, int] = {}
  for row in _detail_rows(details):
    handler = str((row.get('fields') or {}).get('受理人') or '').strip()
    if handler:
      counts[handler] = counts.get(handler, 0) + 1
  return counts


def build_handlers(stats: dict, details: dict) -> dict:
  """超时单 × 详情受理人 → 经常超时的接单人表。

  只统计**能归因到受理人**的超时单；详情有行但受理人字段为空的归「未标注」，
  详情根本没取到的既不归因、也不进「未标注」（那是没查，不是没填）。
  详情覆盖率 = 可归因超时单 / 超时单总数；≥90% 才给「承办总数 / 超时率」，否则只给超时单数。
  """
  overdue = _overdue_list(stats)
  n = len(overdue)
  if not n:
    return {'rows': [], 'coverage': 0.0, 'annotated': False, 'overdue_n': 0}

  handler_of = _handler_of(details)
  has_detail = _detail_ticket_nos(details)
  counts: dict[str, int] = {}
  empties = 0
  for row in overdue:
    no = str(row.get('ticketNo') or '').strip()
    handler = handler_of.get(no)
    if handler:
      counts[handler] = counts.get(handler, 0) + 1
    elif no in has_detail:
      empties += 1

  matched = sum(counts.values())
  coverage = round(matched / n, 3)
  annotated = coverage >= COVERAGE_THRESHOLD
  totals = _detail_counts(details) if annotated else {}

  rows = [{
    'handler': h,
    'overdue_n': c,
    'total': totals.get(h) if annotated else None,
    'rate': _pct(c, totals[h]) if annotated and totals.get(h) else None,
  } for h, c in counts.items() if c >= HANDLER_MIN_N]
  rows.sort(key=lambda r: (-r['overdue_n'], r['handler']))
  if empties >= HANDLER_MIN_N:
    rows.append({'handler': _UNANNOTATED, 'overdue_n': empties, 'total': None, 'rate': None})
  return {'rows': rows, 'coverage': coverage, 'annotated': annotated, 'overdue_n': n}


def _has_usable_text(fields: dict) -> bool:
  """详情里是否有可供归集进展的文本（四字段任一非空）。"""
  return any(str((fields or {}).get(k) or '').strip()
             for k in ('处置过程', '原因分析', '处置总结', '处置时间线'))


def _stratified_pick(rows: list[dict], cap: int) -> list[dict]:
  """按超时时长分段轮流各取 1 条（段内保原降序），直到取满 cap 或取尽。

  分段＝6-12h / 12-24h / 24-48h / 48-72h / >72h；`minutes` 缺失归首段兜底。
  避免「只取最长」（长尾多为等备件/等厂家报告的正常等待）漏掉真正异常的单。
  """
  bands: dict[int, list[dict]] = {}
  for r in rows:
    m = r.get('minutes')
    idx = bisect.bisect_right(_STRATA_MIN, float(m)) if m is not None else 0
    bands.setdefault(idx, []).append(r)
  picked: list[dict] = []
  cursors = {k: 0 for k in bands}
  while len(picked) < cap:
    progressed = False
    for k in sorted(bands):
      if len(picked) >= cap:
        break
      i = cursors[k]
      if i < len(bands[k]):
        picked.append(bands[k][i])
        cursors[k] = i + 1
        progressed = True
    if not progressed:
      break
  return picked


def _summary_samples(stats: dict, details: dict) -> list[dict]:
  """喂模型的载荷：超时单 ≤ 10 条全量，> 10 条按超时时长分段抽检（覆盖各量级，最多 10 单）。

  每条含故障名称 + 处置时间线 + 处置进展原文，按总预算截断。
  """
  by_no = {str(r.get('ticketNo') or '').strip(): (r.get('fields') or {})
           for r in _detail_rows(details)}
  useful = [r for r in _overdue_list(stats)   # 已按时长降序（见 breakdown_compute._overdue_rows）
            if _has_usable_text(by_no.get(str(r.get('ticketNo') or '').strip()) or {})]
  if len(useful) > _SUMMARY_MAX_TICKETS:
    useful = _stratified_pick(useful, _SUMMARY_MAX_TICKETS)
  samples = []
  budget = _SUMMARY_BUDGET
  for row in useful:
    no = str(row.get('ticketNo') or '').strip()
    fields = by_no.get(no) or {}
    progress = ' / '.join(p for p in (
      str(fields.get('处置过程') or '').strip(),
      str(fields.get('原因分析') or '').strip(),
      str(fields.get('处置总结') or '').strip()) if p)
    timeline = str(fields.get('处置时间线') or '').strip()[:_SUMMARY_FIELD_MAX]
    if not progress and not timeline:
      continue
    text = progress[:_SUMMARY_FIELD_MAX]
    cost = len(text) + len(timeline)
    if budget - cost < 0 and samples:
      break
    budget -= cost
    samples.append({
      '工单编号': no,
      '故障名称': str(fields.get('故障名称') or row.get('projectName') or '').strip(),
      '设备类型': str(row.get('equipmentType') or '').strip(),
      '发生时间': str(row.get('occurred') or '').strip(),
      '处理时长': str(row.get('readable') or '').strip(),
      '处置时间线': timeline,
      '处置进展': text,
    })
  return samples


_SYSTEM = (
  '你是数据中心运维分析专家。下面给出本期处理时长超过 6 小时（超时）的故障工单'
  '（按超时时长分段抽检、覆盖不同量级；不超过 10 条时全部给出），每条含故障名称、'
  '设备类型、发生时间、处理时长、处置时间线（「时间 处理人：内容」逐条）与处置进展原文。'
  '请逐单**精简**归纳（每单 1~2 句、每格不超过 60 字）：'
  '①「关键过程」：用简洁、客观的话说明时间花在哪、为什么超过 6 小时'
  '（依据时间线/进展里写明的等待、外协、审批等情节判断；原文没写就点到为止，不编造）；'
  '②「超时情况」：从下面四种正式表述里选一种——'
  '「实际处置耗时较长」（真在处理，多点位维修/更换等）、'
  '「等待外部支持」（等备件/等厂家/等审批/观察期等）、'
  '「处置完成未及时关单」（已具备关单条件却长时间未关单）、'
  '「至今未关单」。前两种属正常运行，后两种属流程问题。'
  '不要把时间节点流水账逐条罗列，只说重点。时间节点**只能用处置时间线里给出的时间**，'
  '不得编造原文没有的时间、原因或人员；处置时间线为空时如实概述已写内容。'
  '**只输出一个 JSON 对象**（不要 Markdown、不要任何额外文字），形如：'
  '{"rows":[{"工单编号":"…","故障名称":"…","关键过程":"…","超时情况":"…"}],'
  '"总结":"…"}。rows 与给出的工单一一对应（顺序不限）；总结一句话点出本期主要问题类型'
  '（如「N 单处置完成未及时关单、M 单等待外部支持」）。使用简体中文、表述规范专业。'
)


def _parse_summary(raw: str) -> dict:
  """解析模型 JSON 输出为 `{rows, summary}`；解析失败返回空 dict（fail-open，不影响报告）。

  rows 每项 `{ticketNo, projectName, process, status}`；只保留至少含一个非空字段的行。
  """
  text = (raw or '').strip()
  lo, hi = text.find('{'), text.rfind('}')
  if lo < 0 or hi <= lo:
    return {}
  try:
    data = json.loads(text[lo:hi + 1])
  except (ValueError, TypeError):
    return {}
  if not isinstance(data, dict):
    return {}
  rows = []
  for it in (data.get('rows') or []):
    if not isinstance(it, dict):
      continue
    no = str(it.get('工单编号') or '').strip()
    name = str(it.get('故障名称') or '').strip()
    process = str(it.get('关键过程') or it.get('拖延原因') or '').strip()
    status = str(it.get('超时情况') or it.get('是否闭环') or '').strip()
    if not (no or name or process):
      continue
    rows.append({'ticketNo': no, 'projectName': name,
                 'process': process, 'status': status})
  summary = str(data.get('总结') or '').strip()
  if not rows and not summary:
    return {}
  return {'rows': rows, 'summary': summary}


async def summarize(stats: dict, details: dict) -> dict:
  """逐单归纳超时单的故障进展，返回 `{rows, summary}`；样本不足或调用/解析失败返回空 dict。"""
  samples = _summary_samples(stats, details)
  if len(samples) < MIN_SUMMARY_SAMPLES:
    logger.info('超时单进展归纳跳过：可归集详情仅 %d 条（< %d）', len(samples), MIN_SUMMARY_SAMPLES)
    return {}
  from core.model_gateway import model_gateway
  messages = [{'role': 'system', 'content': _SYSTEM},
              {'role': 'user', 'content': json.dumps(samples, ensure_ascii=False, indent=1)}]
  max_tokens = min(6000, 200 + 220 * len(samples))
  try:
    raw = await model_gateway.chat(messages=messages, temperature=0, max_tokens=max_tokens,
                                   timeout=60, json_mode=True, caller='breakdown_overdue')
  except Exception as exc:  # noqa: BLE001 —— 归纳失败不能拖垮报告
    logger.warning('超时单进展归纳调用失败：%s', str(exc)[:200])
    return {}
  return _parse_summary(raw)


async def analyze(stats: dict, details: dict) -> dict:
  """编排：接单人统计（确定性）+ 进展归纳（LLM）；单段失败各自降级，整体 fail-open。"""
  try:
    handlers = build_handlers(stats, details)
  except Exception as exc:  # noqa: BLE001
    logger.warning('超时接单人统计失败：%s', str(exc)[:200])
    handlers = {'rows': [], 'coverage': 0.0, 'annotated': False, 'overdue_n': 0}
  try:
    summary = await summarize(stats, details)
  except Exception as exc:  # noqa: BLE001
    logger.warning('超时单进展归纳失败：%s', str(exc)[:200])
    summary = {}
  rows_n = len((summary or {}).get('rows') or [])
  if handlers.get('rows') or rows_n or (summary or {}).get('summary'):
    logger.info('超时分析：接单人 %d 行（覆盖率 %.0f%%），进展归纳 %d 单',
                len(handlers.get('rows') or []), handlers.get('coverage', 0) * 100, rows_n)
  return {'handlers': handlers, 'summary': summary, 'available': True}
