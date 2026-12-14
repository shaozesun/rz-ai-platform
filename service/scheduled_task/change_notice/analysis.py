"""变更合规周报的**六维确定性分析**（纯函数：不连库、不调外部、不调模型）。

输入是同源取数的**已配对事件**（`workflow.collect_events` 的产出，本周一份、上一周一份
可选），输出结构化 dict 供 `weekly_report._build_html` / `_draw_charts` 渲染：

- `overview`   变更概况：总量 / 园区数 / 完成率 / 园区·数据中心·类型·状态分布 / 负责人工作量
- `timing`     耗时与效率：通知时长（开始→完成通知）分位、计划时长分位、开始通知延迟分布、
              跨日进行中计数、环比上一周
- `quality`    质量与合规：复用 `compliance.evaluate_events` + 等级匹配率 + 字段完整率
- `risks`      风险与异常：紧急变更、非工作时段、取消率、高风险未完成、长期进行中
- `bottleneck` 变更特征：园区×规则交叉、变更原因关键词、影响范围关键词、时段/星期分布
- `improvements` 改进措施：由前五维数据**确定性生成**，每条带数据依据，无依据不写
- `ticket_link` 工单关联（可选）：覆盖率 + 专业分布 + 部门分布（来自 mgmt 变更单）
- `scorecard`  综合评分（雷达图）：合规性/完成率/通知及时性/通知时效/风险控制 五维，本期 vs 上期
- `meta`       数据边界：总量、是否有上一期、哪些维度无可用数据（渲染占位，不伪造数字）

**数据边界（决定口径，别越过）**：群消息里 `actual_start`/`actual_end` 常空 → 真实执行
时长不可靠，耗时主打「通知时长 = start_msg_time → end_msg_time」与「计划时长」；
`ticket_no` 常空 → 工单关联只对「有工单号的事件」做，必须给出覆盖率。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from service.scheduled_task.change_notice import build, compliance
from service.scheduled_task.report_templates import window_for

_TZ = ZoneInfo('Asia/Shanghai')

# 开始通知延迟分桶（分钟）：按时/提前、0-5、5-15、15-30、>30
_DELAY_BUCKETS = (
  ('按时/提前', lambda m: m <= 0),
  ('0–5 分钟', lambda m: 0 < m <= 5),
  ('5–15 分钟', lambda m: 5 < m <= 15),
  ('15–30 分钟', lambda m: 15 < m <= 30),
  ('超过 30 分钟', lambda m: m > 30),
)

# 通知时长分布（分钟）：用于「耗时与效率」直方图
_DURATION_BUCKETS = (
  ('≤30 分钟', lambda m: m <= 30),
  ('30–60 分钟', lambda m: 30 < m <= 60),
  ('1–2 小时', lambda m: 60 < m <= 120),
  ('2–4 小时', lambda m: 120 < m <= 240),
  ('4–8 小时', lambda m: 240 < m <= 480),
  ('>8 小时', lambda m: m > 480),
)

# 变更原因关键词（按单**首命中**归类，顺序即优先级）
_REASON_KEYWORDS = (
  ('故障处置', ('故障', '抢修', '应急', '恢复', '修复', '排除')),
  ('日常维护', ('维护', '保养', '巡检', '检查', '清洁', '清理', '例检')),
  ('扩容升级', ('扩容', '升级', '改造', '割接', '迁移', '上线', '部署', '切换', '新增')),
  ('配置调整', ('配置', '调整', '优化', '调优', '参数', '变更')),
  ('安全合规', ('安全', '合规', '漏洞', '加固', '演练', '整改')),
)

# 影响范围关键词（同上，按单首命中）
_SCOPE_KEYWORDS = (
  ('供电系统', ('电', '配电', 'ups', '电池', '柴发')),
  ('制冷系统', ('冷', '空调', '制冷', '水冷', '末端')),
  ('网络通信', ('网络', '交换机', '链路', '通信', '带宽', '光纤')),
  ('消防系统', ('消防', '喷淋', '灭火', '烟感', '防火')),
)

_CONTACT_TOP = 10
_DC_TOP = 10
_IMPROVE_MAX = 6


# ---- 通用助手 --------------------------------------------------------------

def _pct(part: int, total: int) -> str:
  return f'{part / total * 100:.1f}%' if total else '—'


def _percentile(values: list[float], q: float) -> float | None:
  """线性插值分位数（纯标准库，不引 pandas）。空返回 None。"""
  if not values:
    return None
  data = sorted(values)
  if len(data) == 1:
    return float(data[0])
  pos = (len(data) - 1) * q / 100.0
  lo = int(pos)
  hi = min(lo + 1, len(data) - 1)
  frac = pos - lo
  return float(data[lo] * (1 - frac) + data[hi] * frac)


def _summary(values: list[float]) -> dict:
  return {
    'n': len(values),
    'p50': _percentile(values, 50),
    'p90': _percentile(values, 90),
    'max': (max(values) if values else None),
    'min': (min(values) if values else None),
  }


def _minutes_between(start, end) -> float | None:
  """两个 datetime 的分钟差（end - start）；任一缺失或 end<start 返回 None。"""
  if not isinstance(start, datetime) or not isinstance(end, datetime):
    return None
  delta = (end - start).total_seconds() / 60.0
  return delta if delta >= 0 else None


def _classify(text: str, table) -> str:
  """按关键词表逐个检查，命中第一个即返回其类别；都不中返回 ''。"""
  low = (text or '').lower()
  for label, words in table:
    if any(w in low for w in words):
      return label
  return ''


def _is_off_hours(dt: datetime) -> bool:
  return dt.weekday() >= 5 or dt.hour < 8 or dt.hour >= 18


# ---- 窗口 ------------------------------------------------------------------

def prev_week_window(now: datetime | None = None) -> dict:
  """上一周的前一周窗口（`week_window` 再回退 7 天），供环比。结构对齐 `week_window`。"""
  base = now or datetime.now(_TZ)
  start_date, end_date = window_for('weekly', base - timedelta(days=7))
  start = datetime.combine(start_date, datetime.min.time(), tzinfo=_TZ)
  end = start + timedelta(days=7)
  return {
    'start_date': start_date, 'end_date': end_date,
    'start': start, 'end': end,
    'start_s': int(start.timestamp()), 'end_s': int(end.timestamp()),
    'label': f'{start_date.isoformat()} ~ {end_date.isoformat()}',
  }


# ---- 各维度 ----------------------------------------------------------------

def _overview(events: list[dict]) -> dict:
  total = len(events)
  parks: dict[str, int] = {}
  dcs: dict[str, int] = {}
  by_type = {t: 0 for t in build.TYPE_ORDER}
  by_status = {s: 0 for s in build.STATUS_ORDER}
  contacts: dict[str, int] = {}
  for ev in events:
    parks[ev.get('park', '') or '未知'] = parks.get(ev.get('park', '') or '未知', 0) + 1
    dc = ev.get('dc', '') or '未标注'
    dcs[dc] = dcs.get(dc, 0) + 1
    kind = ev.get('type', '未标注')
    by_type[kind] = by_type.get(kind, 0) + 1
    status = ev.get('status', '')
    by_status[status] = by_status.get(status, 0) + 1
    contact = (ev.get('contact') or '').strip()
    if contact:
      contacts[contact] = contacts.get(contact, 0) + 1
  complete = by_status.get('已完成', 0)
  # 通报涉及的**实际变更单数**：按工单号去重（一条工单可对应多次变更，多个事件可能共用一张单）。
  # 与工单侧「变更总量」（按计划实施窗口归属、一单一行）口径不同：这里只数本窗口报文里出现过的单号。
  tickets = {str(ev.get('ticket_no')).strip() for ev in events
             if str(ev.get('ticket_no') or '').strip()}
  return {
    'total': total,
    'ticket_count': len(tickets),
    'park_count': len(parks),
    'complete': complete,
    'complete_rate': _pct(complete, total),
    'by_park': [{'label': k, 'count': v} for k, v in
                sorted(parks.items(), key=lambda x: (-x[1], x[0]))],
    'by_dc': [{'label': k, 'count': v} for k, v in
              sorted(dcs.items(), key=lambda x: (-x[1], x[0]))[:_DC_TOP]],
    'by_type': [{'label': t, 'count': by_type.get(t, 0)} for t in build.TYPE_ORDER],
    'by_status': [{'label': s, 'count': by_status.get(s, 0)} for s in build.STATUS_ORDER],
    'contact_top': [{'label': k, 'count': v} for k, v in
                    sorted(contacts.items(), key=lambda x: (-x[1], x[0]))[:_CONTACT_TOP]],
  }


def _timing(events: list[dict], prev_events: list[dict], window: dict | None) -> dict:
  notify, planned, delays = [], [], []
  open_now = 0
  for ev in events:
    if ev.get('status') == '进行中':
      open_now += 1
    m = _minutes_between(
      (_ts_dt(ev.get('start_msg_time'))), _ts_dt(ev.get('end_msg_time')))
    if m is not None:
      notify.append(m)
    pm = _minutes_between(ev.get('planned_start'), ev.get('planned_end'))
    if pm is not None:
      planned.append(pm)
    if isinstance(ev.get('planned_start'), datetime) and ev.get('start_msg_time'):
      d = (int(ev['start_msg_time']) - int(ev['planned_start'].timestamp())) / 60.0
      delays.append(d)

  buckets = [{'label': lbl, 'count': sum(1 for d in delays if fn(d))}
             for lbl, fn in _DELAY_BUCKETS]
  late = sum(1 for d in delays if d > 0)
  notify_hist = [{'label': lbl, 'count': sum(1 for m in notify if fn(m))}
                 for lbl, fn in _DURATION_BUCKETS]
  timing = {
    'notify': _summary(notify),
    'notify_hist': notify_hist,
    'planned': _summary(planned),
    'start_delay': {
      'sample': len(delays), 'late': late,
      'late_rate': _pct(late, len(delays)), 'buckets': buckets,
    },
    'open_now': open_now,
    'wow': _wow(notify, prev_events),
  }
  return timing


def _wow(notify: list[float], prev_events: list[dict]) -> dict:
  """环比上一周：总量 + 通知时长 P50。上一周为空时相关字段给 None（不当 0）。"""
  prev_notify = []
  for ev in prev_events:
    m = _minutes_between(_ts_dt(ev.get('start_msg_time')),
                         _ts_dt(ev.get('end_msg_time')))
    if m is not None:
      prev_notify.append(m)
  cur_p50 = _percentile(notify, 50)
  prev_p50 = _percentile(prev_notify, 50)
  return {
    'has_prev': bool(prev_events),
    'cur_total': None,  # 由 `build_report` 用本期事件总数填入
    'prev_total': len(prev_events),
    'cur_p50': cur_p50,
    'prev_p50': prev_p50,
    'p50_delta': (cur_p50 - prev_p50) if (cur_p50 is not None and prev_p50 is not None)
                 else None,
  }


def _ts_dt(epoch) -> datetime | None:
  if not epoch:
    return None
  return datetime.fromtimestamp(int(epoch), _TZ)


def _quality(events: list[dict], cfg: compliance.Cfg | None) -> dict:
  result = compliance.evaluate_events(events, cfg)
  total = result['total']
  matches = {'符合': 0, '不符合': 0, '无法判定': 0}
  viol_rows = []
  for ev in events:
    v = build.match_of(ev.get('type', ''), ev.get('contact_level', ''))
    matches[v] = matches.get(v, 0) + 1
    if v == '不符合':
      viol_rows.append(build.to_rows([ev], with_match=True)[0])
  matched = matches['符合'] + matches['不符合']
  fields = (
    ('计划开始', 'planned_start'), ('计划结束', 'planned_end'),
    ('变更操作人', 'contact'), ('工单号', 'ticket_no'),
  )
  completeness = []
  for label, key in fields:
    present = sum(1 for ev in events if ev.get(key))
    completeness.append({'label': label, 'present': present,
                         'missing': total - present,
                         'missing_rate': _pct(total - present, total)})
  return {
    'compliance': result,
    'match': {
      'by': [{'label': k, 'count': v} for k, v in matches.items()],
      'matched': matched,
      'rate': _pct(matches['符合'], matched),
      # 不符合（负责人职级低于该变更等级要求）的逐单明细，供报告附录清单使用
      'violations': viol_rows,
    },
    'completeness': completeness,
  }


def _risks(events: list[dict], window: dict | None) -> dict:
  total = len(events)
  emergency = [ev for ev in events if ev.get('type') == '临时新增紧急变更']
  high_open = [ev for ev in events
               if ev.get('type') in ('高风险变更', '临时新增紧急变更')
               and ev.get('status') != '已完成']
  cancelled = [ev for ev in events if ev.get('status') == '已取消']
  anchored = [ev for ev in events if isinstance(ev.get('planned_start'), datetime)]
  off_hours = [ev for ev in anchored if _is_off_hours(ev['planned_start'])]
  end = window.get('end') if window else None
  long_open = []
  if isinstance(end, datetime):
    for ev in events:
      if (ev.get('status') == '进行中'
          and isinstance(ev.get('planned_end'), datetime)
          and ev['planned_end'] < end):
        long_open.append(ev)
  return {
    'emergency': {'count': len(emergency), 'rate': _pct(len(emergency), total)},
    'high_risk_open': {'count': len(high_open), 'rows': [_risk_row(ev) for ev in high_open]},
    'off_hours': {'count': len(off_hours), 'sample': len(anchored),
                  'rate': _pct(len(off_hours), len(anchored))},
    'cancel': {'count': len(cancelled), 'rate': _pct(len(cancelled), total)},
    'long_running_open': {'count': len(long_open),
                          'rows': [_risk_row(ev) for ev in long_open]},
  }


def _risk_row(ev: dict) -> dict:
  return {
    '园区': ev.get('park', ''), '数据中心': ev.get('dc', ''),
    '维护事项': ev.get('title', ''), '工单号': ev.get('ticket_no', ''),
    '计划开始': build._fmt_time(ev.get('planned_start')),
    '计划结束': build._fmt_time(ev.get('planned_end')),
  }


def _bottleneck(events: list[dict], cfg: compliance.Cfg | None) -> dict:
  cfg = cfg or compliance.Cfg()
  parks = sorted({ev.get('park', '') or '未知' for ev in events})
  rules = [(r.key, r.title) for r in compliance.RULES]
  counts = {(p, k): 0 for p in parks for k, _ in rules}
  for ev in events:
    park = ev.get('park', '') or '未知'
    for rule in compliance.RULES:
      verdict, _ = rule.fn(ev, cfg)
      if verdict is False:
        counts[(park, rule.key)] += 1
  park_rule = {
    'parks': parks,
    'rules': [t for _, t in rules],
    'matrix': [[counts[(p, k)] for k, _ in rules] for p in parks],
  }
  reason = _keyword_dist(events, 'reason', _REASON_KEYWORDS)
  scope = _keyword_dist(events, 'scope', _SCOPE_KEYWORDS)
  by_hour = [0] * 24
  by_weekday = [0] * 7
  for ev in events:
    ps = ev.get('planned_start')
    if isinstance(ps, datetime):
      by_hour[ps.hour] += 1
      by_weekday[ps.weekday()] += 1
  return {
    'park_rule': park_rule,
    'reason': reason,
    'scope': scope,
    'by_hour': [{'hour': h, 'count': c} for h, c in enumerate(by_hour)],
    'by_weekday': [{'label': lbl, 'count': by_weekday[i]} for i, lbl in
                   enumerate(('周一', '周二', '周三', '周四', '周五', '周六', '周日'))],
  }


def _keyword_dist(events: list[dict], field: str, table) -> dict:
  """按单首命中把某自由文本字段归类；空文本不进分母。"""
  total = 0
  buckets: dict[str, int] = {}
  for ev in events:
    text = (ev.get(field) or '').strip()
    if not text:
      continue
    total += 1
    label = _classify(text, table) or '其他'
    buckets[label] = buckets.get(label, 0) + 1
  order = [lbl for lbl, _ in table] + ['其他']
  rows = [{'label': lbl, 'count': buckets.get(lbl, 0)} for lbl in order
          if buckets.get(lbl, 0)]
  return {'sample': total, 'rows': rows}


def _improvements(overview: dict, timing: dict, quality: dict, risks: dict,
                  bottleneck: dict, ticket_link: dict) -> list[dict]:
  """由前五维数据**确定性生成**改进项，每条带数据依据；无信号不出项。"""
  items: list[dict] = []
  comp = quality['compliance']
  rule_park = {
    r['title']: {} for r in comp['rules']
  }
  for d in comp['detail_rows']:
    t = d.get('规则', '')
    park = d.get('园区', '')
    rule_park.setdefault(t, {})
    rule_park[t][park] = rule_park[t].get(park, 0) + 1
  for rule in comp['rules']:
    if rule['violations'] <= 0:
      continue
    top = sorted(rule_park.get(rule['title'], {}).items(),
                 key=lambda x: (-x[1], x[0]))[:1]
    where = f'，集中在{top[0][0]}（{top[0][1]} 次）' if top else ''
    items.append({
      'title': f"提升「{rule['title']}」合规性",
      'basis': f"本周命中 {rule['violations']} 次，占 {_pct(rule['violations'], comp['total'])}{where}",
      'action': '对高频园区开展通知规范宣导，关键节点按时发送。',
    })
  if risks['emergency']['count'] > 0:
    items.append({
      'title': '压降临时新增紧急变更',
      'basis': f"本周 {risks['emergency']['count']} 次，占 {risks['emergency']['rate']}",
      'action': '推动计划性变更，减少临时紧急变更比例。',
    })
  if risks['off_hours']['sample'] >= 5 and _rate_of(risks['off_hours']) >= 20:
    items.append({
      'title': '收敛非工作时段变更',
      'basis': f"非工作时段 {risks['off_hours']['count']} 次，占 {risks['off_hours']['rate']}",
      'action': '评估非工作时段变更的必要性，加强夜间值守与审批。',
    })
  if risks['long_running_open']['count'] > 0:
    items.append({
      'title': '清理长期进行中变更',
      'basis': f"计划结束已过仍为进行中 {risks['long_running_open']['count']} 条",
      'action': '逐条核实状态，及时补发完成通知并更新工单。',
    })
  miss = {c['label']: c for c in quality['completeness']}
  ticket = miss.get('工单号')
  if ticket and _missing_high(ticket):
    items.append({
      'title': '补充变更工单号',
      'basis': f"工单号缺失率 {ticket['missing_rate']}，影响工单关联与专业/部门维度",
      'action': '在变更通知中携带工单号，便于与综合管理平台工单对齐。',
    })
  return items[:_IMPROVE_MAX]


def _rate_of(section: dict) -> float:
  rate = section.get('rate', '—')
  try:
    return float(str(rate).rstrip('%'))
  except ValueError:
    return 0.0


def _missing_high(field: dict) -> bool:
  """工单号缺失率 >= 50% 才建议补充（避免零星缺失也出项）。"""
  rate = field.get('missing_rate', '—')
  try:
    return float(str(rate).rstrip('%')) >= 50
  except ValueError:
    return False


def _ticket_link(events: list[dict], ticket_meta: dict | None) -> dict:
  with_no = [ev for ev in events if ev.get('ticket_no')]
  if not ticket_meta:
    return {'available': False, 'coverage': '—', 'hit': 0,
            'by_specialty': [], 'by_dept': [],
            'with_ticket': len(with_no), 'total': len(events)}
  spec: dict[str, int] = {}
  dept: dict[str, int] = {}
  hit = 0
  for ev in with_no:
    meta = ticket_meta.get(ev['ticket_no'])
    if not meta:
      continue
    hit += 1
    s = meta.get('specialty') or '未标注'
    d = meta.get('dept') or '未标注'
    spec[s] = spec.get(s, 0) + 1
    dept[d] = dept.get(d, 0) + 1
  return {
    'available': hit > 0,
    'with_ticket': len(with_no),
    'total': len(events),
    'coverage': _pct(hit, len(with_no)) if with_no else '—',
    'hit': hit,
    'by_specialty': [{'label': k, 'count': v} for k, v in
                     sorted(spec.items(), key=lambda x: (-x[1], x[0]))],
    'by_dept': [{'label': k, 'count': v} for k, v in
                sorted(dept.items(), key=lambda x: (-x[1], x[0]))[:_DC_TOP]],
  }


# ---- 综合评分（雷达图）-----------------------------------------------------
# 自包含实现：**不 import `report/common.py`**——它顶部 `import pandas`，而本模块要能被
# `test_analysis` 无 pandas 直跑。口径与「五类兄弟报告」的综合评分一致：每维 0–100 分，
# 越高越好。band/clamp 仅三行，就地实现。

_SCORE_DIMS = (
  ('合规性', '变更通知流程符合判定规则的比例，越高说明通知越规范'),
  ('完成率', '已完成变更占全部变更的比例，反映变更闭环情况'),
  ('通知及时性', '按计划开始时间准时（或提前）发送开始通知的比例'),
  ('通知时效', '开始通知到完成通知的耗时水平，越短分越高'),
  ('风险控制', '按紧急变更、非工作时段、取消等风险信号扣分的结果'),
)


def _clamp(value) -> float:
  return max(0.0, min(100.0, float(value)))


def _rnd(value) -> float:
  """分值取整：整数不带小数（100 / 85），其余保留一位（81.8）。"""
  v = round(_clamp(value), 1)
  return int(v) if float(v).is_integer() else v


def _band(value, bands) -> float:
  """分档给分：bands=((上限, 分数), …) 升序；超过最后一档取该档分；None → 0。"""
  if value is None:
    return 0.0
  for cut, score in bands:
    if float(value) <= cut:
      return float(score)
  return float(bands[-1][1]) if bands else 0.0


def _period_scores(overview: dict, timing: dict, quality: dict,
                   risks: dict) -> dict:
  """把一期的统计折成 5 个 0–100 维度分（纯数值，独立可测）。"""
  total = overview['total'] or 0
  rate = quality['compliance'].get('compliance_rate')
  compliance = (rate or 0.0) * 100.0
  complete = (overview['complete'] / total * 100.0) if total else 0.0
  delay = timing['start_delay']
  sample = delay['sample']
  timely = ((sample - delay['late']) / sample * 100.0) if sample else 0.0
  speed = _band(timing['notify']['p50'],
                ((30, 100), (60, 85), (120, 70), (240, 50), (480, 30), (1e9, 10)))
  emg = (risks['emergency']['count'] / total * 100.0) if total else 0.0
  off_sample = risks['off_hours']['sample'] or 0
  off = (risks['off_hours']['count'] / off_sample * 100.0) if off_sample else 0.0
  cancel = (risks['cancel']['count'] / total * 100.0) if total else 0.0
  control = _clamp(100.0 - (emg + 0.5 * off + cancel))
  return {
    '合规性': compliance,
    '完成率': complete,
    '通知及时性': timely,
    '通知时效': speed,
    '风险控制': control,
  }


def _scorecard(overview: dict, timing: dict, quality: dict, risks: dict,
               prev_events: list[dict], cfg: compliance.Cfg | None) -> dict:
  """本期 vs 上一期综合评分。无上一期 → `has_prev=False`、上一期分回填本期分。

  结构对齐 `report.common._build_scorecard`（`_draw_scorecard` 只读
  `r['维度']` / `sc['cur']` / `sc['prev']`）。
  """
  cur = _period_scores(overview, timing, quality, risks)
  if prev_events:
    prev = _period_scores(
      _overview(prev_events),
      _timing(prev_events, [], None),
      _quality(prev_events, cfg),
      _risks(prev_events, None),
    )
    has_prev = True
  else:
    prev = dict(cur)
    has_prev = False
  rows, cur_list, prev_list = [], [], []
  for dim, meaning in _SCORE_DIMS:
    c, p = _rnd(cur[dim]), _rnd(prev[dim])
    rows.append({'维度': dim, '含义': meaning, '本期': c, '上一期': p})
    cur_list.append(c)
    prev_list.append(p)
  return {'rows': rows, 'cur': cur_list, 'prev': prev_list, 'has_prev': has_prev}


# ---- 汇总 ------------------------------------------------------------------

def build_report(cur_events: list[dict], prev_events: list[dict] | None = None,
                 *, ticket_meta: dict | None = None, window: dict | None = None,
                 cfg: compliance.Cfg | None = None) -> dict:
  """六维分析总入口。`cur_events` 已归属本周；`prev_events` 只用于环比（可为空）。"""
  prev_events = prev_events or []
  overview = _overview(cur_events)
  timing = _timing(cur_events, prev_events, window)
  timing['wow']['cur_total'] = overview['total']
  quality = _quality(cur_events, cfg)
  risks = _risks(cur_events, window)
  bottleneck = _bottleneck(cur_events, cfg)
  ticket_link = _ticket_link(cur_events, ticket_meta)
  improvements = _improvements(overview, timing, quality, risks, bottleneck,
                               ticket_link)
  scorecard = _scorecard(overview, timing, quality, risks, prev_events, cfg)

  empty = []
  if timing['notify']['n'] == 0:
    empty.append('notify_duration')
  if timing['planned']['n'] == 0:
    empty.append('planned_duration')
  if bottleneck['reason']['sample'] == 0:
    empty.append('reason')
  if bottleneck['scope']['sample'] == 0:
    empty.append('scope')
  if not ticket_link['available']:
    empty.append('ticket_link')

  return {
    'overview': overview,
    'timing': timing,
    'quality': quality,
    'risks': risks,
    'bottleneck': bottleneck,
    'improvements': improvements,
    'ticket_link': ticket_link,
    'scorecard': scorecard,
    'meta': {
      'total': overview['total'],
      'has_prev': bool(prev_events),
      'empty': empty,
    },
  }
