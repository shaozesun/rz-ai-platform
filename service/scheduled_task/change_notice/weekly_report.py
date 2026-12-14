"""**变更分析报告**（合并版 · `changenotice__nationwide__{weekly|monthly}`）。

把原来的「变更通知合规周报」与「变更工单分析报告」合成**一份**：工单经营分析（13 章、
成熟流水线 + 分章解读）为主体，通知合规审查作为增补的 3 章 + 附录补进去。引擎是
`report.workflow.run_report_workflow`（传 `MERGED_CHANGE_SPEC`），本模块只负责**合规章
的数据生产**——一个 `stats_hook`：读群消息（`collect_events`）→ `analysis.build_report`
算合规统计 → 塞进 `stats['notice']` → 画合规两张图。

窗口由工单流水线按预设周期算（周报＝上一个完整自然周、月报＝上一个自然月），hook 拿到的
是 `(start_date, end_date)`，这里转成事件过滤用的 `_window_dict`。合规取数带回看
`CHANGE_COMPLIANCE_LOOKBACK_DAYS` 天，只为补齐跨周「开始通知」（`_merge` 按工单号把开始+
完成两条通知配成一行，跨周时开始通知落在回看区）。

合规统计全部确定性（0 次正文 LLM）；工单侧章节照旧走分章解读。合规无数据时 `stats['notice']`
缺失，三章出占位、报告照出（fail-soft）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from config.settings import settings
from models.scheduled_task import RunStatus
from service.scheduled_task import repository as repo
from service.scheduled_task.change_notice import analysis, compliance
from service.scheduled_task.change_notice.workflow import collect_events
from service.scheduled_task.report import common as report_common
from service.scheduled_task.report import render as report_render
from service.scheduled_task.report.spec import MERGED_CHANGE_SPEC
from service.scheduled_task.report.workflow import run_report_workflow
from service.scheduled_task.report_templates import window_for

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Shanghai')
_SCOPE = '全国'
_TITLE = '变更分析报告'


# ---- 窗口 ------------------------------------------------------------------

def week_window(now: datetime | None = None) -> dict:
  """上一个完整自然周：[上周一 00:00, 本周一 00:00)，Asia/Shanghai。"""
  start_date, end_date = window_for('weekly', now)
  start = datetime.combine(start_date, dtime.min, tzinfo=_TZ)
  end = datetime.combine(start_date + timedelta(days=7), dtime.min, tzinfo=_TZ)
  return {
    'start_date': start_date, 'end_date': end_date,
    'start': start, 'end': end,
    'start_s': int(start.timestamp()), 'end_s': int(end.timestamp()),
    'label': f'{start_date.isoformat()} ~ {end_date.isoformat()}',
  }


def _window_dict(start_date, end_date) -> dict:
  """把工单流水线给的 `(start_date, end_date)` 转成事件过滤用的窗口 dict。

  `end` 取 end_date 次日 0 点（左闭右开），`analysis._risks` 用 `window['end']` 与计划结束
  时间比较判「长期进行中」，故必须是带时区的 datetime。
  """
  start = datetime.combine(start_date, dtime.min, tzinfo=_TZ)
  end = datetime.combine(end_date + timedelta(days=1), dtime.min, tzinfo=_TZ)
  return {
    'start_date': start_date, 'end_date': end_date,
    'start': start, 'end': end,
    'start_s': int(start.timestamp()), 'end_s': int(end.timestamp()),
    'label': f'{start_date.isoformat()} ~ {end_date.isoformat()}',
  }


def _attribution_ts(event: dict) -> int:
  """事件归属时刻：完成通知 > 开始通知 > 消息时间（都取最早那次）。"""
  return int(event.get('end_msg_time') or event.get('start_msg_time')
             or event.get('msg_time') or 0)


def _lookback_days() -> int:
  return max(0, int(getattr(settings, 'CHANGE_COMPLIANCE_LOOKBACK_DAYS', 7) or 0))


def _events_in(events: list[dict], window: dict) -> list[dict]:
  return [e for e in events
          if window['start_s'] <= _attribution_ts(e) < window['end_s']]


def _day_axis(start_date, end_date) -> list[str]:
  """[start, end] 每个自然日的 ISO 串（含两端），顺序对齐趋势图 `labels`。"""
  out: list[str] = []
  d = start_date
  while d <= end_date:
    out.append(d.isoformat())
    d += timedelta(days=1)
  return out


async def _notice_inflight(win: dict, labels: list[str]) -> list[int]:
  """每个自然日「变更统计」条数 = 页面同日 `total`（`len(collect_events(当天窗口))`）。

  与页面 `/change-notices/overview` 同源：同一 `(当天 00:00, 次日 00:00)` 窗口、同一
  `collect_events` 合并口径，故在**任一库**上都恰好等于该库当天的页面数字（本地=本地页面，
  生产=生产页面）。单日取数失败记 0（不拖垮报告）。
  """
  days = _day_axis(win['start_date'], win['end_date'])
  if not labels or len(days) != len(labels):
    return []
  counts: list[int] = []
  for day in days:
    start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=_TZ)
    end = start + timedelta(days=1)
    try:
      events = await collect_events(int(start.timestamp()), int(end.timestamp()))
      counts.append(len(events))
    except Exception as e:                       # noqa: BLE001 — 单日失败记 0，章节照出
      logger.warning('[ChangeNotice] 取 %s 变更统计失败: %s', day, str(e)[:200])
      counts.append(0)
  return counts


# ---- 图表 ------------------------------------------------------------------

def _planned_charts(result: dict) -> set[str]:
  """按数据是否可画决定出哪些图（HTML 与 `_draw_charts` 共用，避免引用不存在的图）。"""
  charts: set[str] = set()
  comp = result['quality']['compliance']
  ov = result['overview']
  bn = result['bottleneck']
  sc = result.get('scorecard') or {}
  if sc.get('rows') and ov['total'] >= report_common.CHART_MIN_ROWS:
    charts.add('chart_scorecard')
  if comp['by_park']:
    charts.add('chart_park')
  if sum(r['count'] for r in ov['by_type']) > 0:
    charts.add('chart_type')
  if sum(r['count'] for r in bn['by_hour']) > 0:
    charts.add('chart_hour')
  if any(v > 0 for row in bn['park_rule']['matrix'] for v in row):
    charts.add('chart_park_rule')
  return charts


# 每张图的沙箱绘制源码（依赖注入的 common.py 助手；**图上不加任何文字/数字标签**）。
_CHART_CODE = {
  'chart_scorecard': (
    '_sc = _d["scorecard"]\n'
    '_draw_scorecard(_sc, "chart_scorecard", _plt, rz_save,'
    ' show_prev=_sc.get("has_prev", True))\n'
  ),
  'chart_park': (
    '_bp = _d["by_park"]\n'
    '_names = [p["park"] for p in _bp]\n'
    '_rates = [(p["compliant"] / (p["compliant"] + p["violation"]) * 100)'
    ' if (p["compliant"] + p["violation"]) else 0 for p in _bp]\n'
    '_fig, _ax = _plt.subplots(figsize=(8.2, max(4.6, 0.5 * len(_names) + 1.6)))\n'
    '_dots_rate(_ax, _names, _rates, _colors)\n'
    '_ax.set_xlabel("合规率（%）")\n'
    "_emit(_fig, 'chart_park', _plt, rz_save)\n"
  ),
  'chart_type': (
    '_tp = [(r["label"], r["count"]) for r in _d["by_type"] if r["count"] > 0]\n'
    '_fig, _ax = _plt.subplots(figsize=(6.0, 4.4))\n'
    '_donut(_ax, [a for a, _b in _tp], [b for _a, b in _tp], _colors)\n'
    "_emit(_fig, 'chart_type', _plt, rz_save)\n"
  ),
  'chart_hour': (
    '_h = _d["by_hour"]\n_xs = list(range(len(_h)))\n'
    '_fig, _ax = _plt.subplots(figsize=(8.2, 5.0))\n'
    '_ax.bar(_xs, [r["count"] for r in _h], width=_bar_width(len(_xs)),'
    ' color=_ordered_colors(len(_xs)), edgecolor="white", linewidth=0.5)\n'
    '_ax.set_xticks(_xs)\n_ax.set_xticklabels([str(r["hour"]) for r in _h])\n'
    '_ax.set_xlabel("计划开始时刻（时）")\n_ax.set_ylabel("变更量")\n'
    '_int_ticks(_ax, "y")\n_ax.grid(True, axis="y")\n'
    "_emit(_fig, 'chart_hour', _plt, rz_save)\n"
  ),
  'chart_park_rule': (
    '_pr = _d["park_rule"]\n'
    '_fig, _ax = _plt.subplots(figsize=(8.2, max(4.0, 0.6 * len(_pr["parks"]) + 1.6)))\n'
    '_stacked_barh(_ax, _pr["parks"], _pr["rules"], _pr["matrix"], _colors,'
    ' ncol=len(_pr["rules"]))\n'
    '_ax.set_xlabel("违规次数")\n'
    "_emit(_fig, 'chart_park_rule', _plt, rz_save)\n"
  ),
}


async def _draw_charts(ds_dir: Path, result: dict, charts: set[str]) -> None:
  """沙箱里画图（拼接 report/common.py，复用它统一的柱宽/图例/存图助手）。"""
  if not charts:
    return
  common_src = Path(report_common.__file__).read_text(encoding='utf-8')
  ov = result['overview']
  comp = result['quality']['compliance']
  payload = json.dumps({
    'scorecard': result['scorecard'],
    'by_park': [{'park': p['park'], 'compliant': p['compliant'],
                 'violation': p['violation']} for p in comp['by_park']],
    'by_type': ov['by_type'],
    'by_hour': result['bottleneck']['by_hour'],
    'park_rule': result['bottleneck']['park_rule'],
  }, ensure_ascii=False)
  order = ['chart_scorecard', 'chart_park', 'chart_type',
           'chart_hour', 'chart_park_rule']
  body = ''.join(_CHART_CODE[name] for name in order if name in charts)
  code = (
    common_src + '\nimport json as _json\n'
    + '_plt = rz_setup()\n'
    + f'_d = _json.loads({payload!r})\n'
    + '_colors = _plt.rcParams["axes.prop_cycle"].by_key()["color"]\n'
    + body
  )
  await report_render.run_in_sandbox(code, ds_dir, label='变更周报出图')


# ---- 合并版：合规数据生产 + 合规图 -------------------------------------------
#
# 合并报告的图号由 `MERGED_CHANGE_SPEC.charts` 固定：合规两张图是 14/15
# （`14_notice_hour` / `15_notice_park_rule`）。`render._chart` 用 `chart.file` 去
# `charts/` 目录里找同名 PNG，找不到就出「本次无可用数据」占位 —— 所以这两张图必须
# **按 spec 里的文件名**落盘，不能沿用旧周报的 `chart_hour`/`chart_park_rule`。

_NOTICE_CHART_FILES = {
  'chart_hour': '14_notice_hour',
  'chart_park_rule': '15_notice_park_rule',
}


async def _draw_notice_charts(ds_dir: Path, result: dict) -> None:
  """把合规侧「变更时段分布」「园区 × 规则违规构成」画成 spec 指定的文件名。"""
  bn = result['bottleneck']
  plan = []
  if sum(r['count'] for r in bn['by_hour']) > 0:
    plan.append('chart_hour')
  if any(v > 0 for row in bn['park_rule']['matrix'] for v in row):
    plan.append('chart_park_rule')
  if not plan:
    return
  payload = json.dumps({
    'by_hour': bn['by_hour'],
    'park_rule': bn['park_rule'],
  }, ensure_ascii=False)
  body = ''.join(
    _CHART_CODE[name].replace(f"'{name}'", f"'{_NOTICE_CHART_FILES[name]}'")
    for name in plan)
  common_src = Path(report_common.__file__).read_text(encoding='utf-8')
  code = (
    common_src + '\nimport json as _json\n'
    + '_plt = rz_setup()\n'
    + f'_d = _json.loads({payload!r})\n'
    + '_colors = _plt.rcParams["axes.prop_cycle"].by_key()["color"]\n'
    + body
  )
  await report_render.run_in_sandbox(code, ds_dir, label='变更合规出图')


async def _draw_trend_inflight(ds_dir: Path, stats: dict, inflight: list[int]) -> None:
  """用沙箱**覆盖** `01_trend.png`：在本期/上一期两条线之外，补「当日进行中」右轴线。

  为什么二次绘制：趋势图在 `run_compute` 期就画了（那时通知事件还没取到），钩子里才有
  `inflight`。画法与 `change_compute` 原图一致（本期实线 / 上一期虚线），右轴补一条
  （方形点）表示每日变更统计条数。图上不加任何文字/数字（硬规则），标题由 HTML 侧渲染。
  """
  trend = stats.get('trend') or {}
  labels = trend.get('labels') or []
  cur = trend.get('cur') or []
  prev = trend.get('prev') or []
  if not labels or not cur or len(inflight) != len(labels):
    return
  payload = json.dumps({
    'labels': labels, 'cur': cur, 'prev': prev, 'inflight': inflight,
  }, ensure_ascii=False)
  body = (
    "_labels = _d['labels']; _cur = _d['cur']; _prev = _d['prev']; _infl = _d['inflight']\n"
    '_CUR, _PREV, _INF = _colors[0], _colors[1], _colors[2]\n'
    '_fig, _ax = _plt.subplots()\n'
    "_l1, = _ax.plot(range(len(_cur)), _cur, marker='o', label='本期', color=_CUR)\n"
    "_l2, = _ax.plot(range(len(_prev)), _prev, marker='o', linestyle='--',"
    " label='上一期', color=_PREV)\n"
    "_ax.set_xlabel('日期'); _ax.set_ylabel('变更单量')\n"
    '_ax2 = _ax.twinx()\n'
    "_l3, = _ax2.plot(range(len(_infl)), _infl, marker='s', label='当日进行中', color=_INF)\n"
    "_ax2.set_ylabel('当日进行中（单）')\n"
    '_date_axis(_ax, _labels)\n'
    "_int_ticks(_ax, 'y'); _int_ticks(_ax2, 'y')\n"
    "_legend_below(_ax, handles=[_l1, _l2, _l3],"
    " labels=['本期', '上一期', '当日进行中'], ncol=3)\n"
    "_emit(_fig, '01_trend', _plt, rz_save)\n"
  )
  common_src = Path(report_common.__file__).read_text(encoding='utf-8')
  code = (
    common_src + '\nimport json as _json\n'
    + '_plt = rz_setup()\n'
    + f'_d = _json.loads({payload!r})\n'
    + '_colors = _plt.rcParams["axes.prop_cycle"].by_key()["color"]\n'
    + body
  )
  await report_render.run_in_sandbox(code, ds_dir, label='变更趋势出图')


async def _notice_hook(stats: dict, ds_dir: Path, cur_win, prev_win) -> None:
  """`run_report_workflow` 的 stats_hook：把合规统计塞进 `stats['notice']` 并画图。

  `cur_win`/`prev_win` 是工单流水线算好的 `(start_date, end_date)`。一次取数覆盖
  「回看起点 ~ 本期结束」，再按窗口切成本期/上一期供环比。任何异常只记日志、不抛
  （`run_report_workflow` 也会兜，但这里主动兜可保留更精确的错误信息）。
  """
  win = _window_dict(*cur_win)
  prev_w = _window_dict(*prev_win)
  try:
    events_all = await collect_events(
      prev_w['start_s'] - _lookback_days() * 86400, win['end_s'])
    cur_events = _events_in(events_all, win)
    # 趋势表「当日进行中」＝该自然日变更统计条数（= 页面同日 total，构造上一致），
    # 写入 stats['trend']['inflight'] 供 render 出列，并用沙箱覆盖 01_trend 加回归线。
    _labels = (stats.get('trend') or {}).get('labels') or []
    _inflight = await _notice_inflight(win, _labels)
    if any(_inflight):
      stats.setdefault('trend', {})['inflight'] = _inflight
      try:
        await _draw_trend_inflight(ds_dir, stats, _inflight)
      except Exception as e:                       # noqa: BLE001 — 出图失败保留裸 cur/prev 图
        logger.warning('[ChangeNotice] 趋势进行中出图失败（保留原图）: %s', str(e)[:200])
    if not cur_events:
      logger.info('[ChangeNotice] 本期无变更通知，合规章节出占位')
      return
    cfg = compliance.Cfg(
      late_grace_minutes=int(settings.CHANGE_COMPLIANCE_LATE_START_GRACE_MINUTES),
    )
    result = analysis.build_report(
      cur_events, _events_in(events_all, prev_w),
      ticket_meta=None, window=win, cfg=cfg)
    stats['notice'] = result
    # KPI 卡：本周通报涉及的**实际变更单数**（按工单号去重，与工单侧「变更总量」口径不同）
    ticket_count = (result.get('overview') or {}).get('ticket_count') or 0
    stats.setdefault('kpi', {})['notice_tickets'] = {
      'value': str(ticket_count),
      'sub': '按工单号去重',
    }
    try:
      await _draw_notice_charts(ds_dir, result)
    except Exception as e:                       # noqa: BLE001 — 缺图按占位处理
      logger.warning('[ChangeNotice] 合规出图失败（缺图按占位处理）: %s',
                     str(e)[:200])
  except Exception as e:                         # noqa: BLE001 — 合规失败不拖垮报告
    logger.warning('[ChangeNotice] 合规取数/统计失败（章节出占位）: %s',
                   str(e)[:200])


# ---- HTML ------------------------------------------------------------------

def _rate_text(ok: int, total: int) -> str:
  return f'{ok / total * 100:.1f}%' if total else '—'


def _rate_frac(value) -> str:
  return f'{value * 100:.1f}%' if value is not None else '—'


def _fig(charts: set[str], name: str, title: str, width: str | None = None) -> str:
  if name not in charts:
    return ''
  e = report_render._e
  style = f' style="max-width:{width}"' if width else ''
  return (f'<div class="figblock"><div class="figure">{e(title)}</div>'
          f'<img src="charts/{name}.png"{style}/></div>')


def _note(text: str) -> str:
  return f'<p class="note">{report_render._e(text)}</p>'


def _table_or_note(headers: list[str], rows: list[list], empty_text: str) -> str:
  if not rows:
    return _note(empty_text)
  return report_render._table(headers, rows)


_PAIR_CHUNK = 8   # 单张横排表最多 8 个类别列，超出分段，避免 A4 横向溢出


def _pair_table(label_head: str, value_head: str, rows: list[list],
                empty_note: str) -> str:
  """两列「标签 + 计数」表改为横排：类别做表头、计数做一行（省竖向空间、便于扫读）。

  类别多于 `_PAIR_CHUNK` 时拆成多张横表（Top10 → 8 + 2），避免 A4 里被挤成一字一行。
  """
  if not rows:
    return _note(empty_note)
  out = []
  for i in range(0, len(rows), _PAIR_CHUNK):
    part = rows[i:i + _PAIR_CHUNK]
    head = [label_head] + [r[0] for r in part]
    body = [[value_head] + [r[1] for r in part]]
    out.append(report_render._table(head, body))
  return ''.join(out)


_CHAPTERS = (
  (1, '关键指标'),
  (2, '变更概况'),
  (3, '耗时与效率'),
  (4, '质量与合规'),
  (5, '风险与异常'),
  (6, '变更特征分析'),
  (7, '改进措施与跟踪'),
)
_APPENDIX_TITLE = '附录：不合规明细清单'


def _build_html(result: dict, window: dict, period_label: str,
                generated_at: str, charts: set[str]) -> str:
  card, table, esc = report_render._card, report_render._table, report_render._e
  hm = report_common._human_minutes
  score = report_render._score_text
  ov = result['overview']
  timing = result['timing']
  quality = result['quality']
  comp = quality['compliance']
  risks = result['risks']
  bn = result['bottleneck']
  tl = result['ticket_link']
  total = ov['total']
  notify = timing['notify']
  planned = timing['planned']
  delay = timing['start_delay']
  wow = timing['wow']

  # ---- 第 1 章：关键指标（卡片前置 + 综合评分雷达）----
  ch1_cards = ''.join([
    card('变更总数', str(total), '本周已配对变更'),
    card('完成率', ov['complete_rate'], f"已完成 {ov['complete']} 单"),
    card('合规率', _rate_frac(comp['compliance_rate']),
         f"合规 {comp['compliant_events']} 单"),
    card('等级匹配率', quality['match']['rate'],
         f"可判定 {quality['match']['matched']} 单"),
    card('临时紧急变更', str(risks['emergency']['count']), risks['emergency']['rate']),
    card('长期进行中', str(risks['long_running_open']['count']), '计划结束已过未完成'),
  ])
  sc = result.get('scorecard') or {}
  sc_rows = sc.get('rows') or []
  has_prev = bool(sc.get('has_prev'))
  ch1_score = ''
  if 'chart_scorecard' in charts and sc_rows:
    score_body = []
    for row in sc_rows:
      cur_val, prev_val = float(row['本期']), float(row['上一期'])
      if has_prev:
        delta = cur_val - prev_val
        delta_text = ('持平' if abs(delta) < 1e-9
                      else ('+' if delta > 0 else '') + score(delta))
        score_body.append([row['维度'], score(cur_val), score(prev_val), delta_text])
      else:
        score_body.append([row['维度'], score(cur_val)])
    headers = (['评分维度', '本期', '上一期', '变化'] if has_prev
               else ['评分维度', '本期'])
    meanings = [(r.get('维度', ''), r.get('含义', '')) for r in sc_rows if r.get('含义')]
    title = '图 1　关键指标综合评分' + ('（本期 vs 上一期）' if has_prev else '')
    ch1_score = (
      _fig(charts, 'chart_scorecard', title, width='60%')
      + table(headers, score_body)
      + '<div class="dim-meanings"><p class="note"><b>评分维度含义</b></p><ul>'
      + ''.join(f'<li><b>{esc(d)}</b>：{esc(m)}</li>' for d, m in meanings)
      + '</ul></div>'
      + _note('每项 0–100 分，越高越好；'
              + ('与上一周同口径对比，规则见各维度说明。' if has_prev
                 else '本周无上一期数据，仅列本期。'))
    )
  ch1 = (
    '<div class="section" id="sec-1"><h2>1. 关键指标</h2>'
    f'<div class="kpi-grid">{ch1_cards}</div>'
    f'{ch1_score}</div>'
  )

  # ---- 第 2 章：变更概况 ----
  if tl['available']:
    ch2_link = (
      '<h3>专业分布（工单关联）</h3>'
      f'{_pair_table("专业", "变更量", [[p["label"], p["count"]] for p in tl["by_specialty"]], "无专业分布数据。")}'
      '<h3>部门分布（工单关联）</h3>'
      f'{_pair_table("部门", "变更量", [[p["label"], p["count"]] for p in tl["by_dept"]], "无部门分布数据。")}'
      + _note(f"工单关联覆盖 {tl['hit']}/{tl['with_ticket']}（有工单号事件），"
              f"关联率 {tl['coverage']}；未关联的按缺失统计、不并入分布。")
    )
  else:
    ch2_link = _note(
      f"专业与部门维度无可用数据：本周有工单号的变更 {tl['with_ticket']} 条、"
      f"关联命中 {tl['hit']} 条（覆盖率 {tl['coverage']}）。")
  ch2 = (
    '<div class="section" id="sec-2"><h2>2. 变更概况</h2>'
    f'{_fig(charts, "chart_type", "图 2　变更类型分布", width="55%")}'
    '<h3>园区分布</h3>'
    f'{_pair_table("园区", "变更量", [[p["label"], p["count"]] for p in ov["by_park"]], "无园区分布数据。")}'
    '<h3>数据中心分布（Top N）</h3>'
    f'{_pair_table("数据中心", "变更量", [[p["label"], p["count"]] for p in ov["by_dc"]], "无数据中心分布数据。")}'
    '<h3>变更操作人工作量（Top N）</h3>'
    f'{_pair_table("变更操作人", "变更量", [[p["label"], p["count"]] for p in ov["contact_top"]], "变更通知未填写变更操作人。")}'
    f'{ch2_link}'
    + _note('数据来源：各园区「日常运维工作」群的每日变更通知，一条变更工单可拆为多次'
            '日常变更；统计以群消息为准，工单号缺失的事件不参与工单关联。')
    + '</div>'
  )

  # ---- 第 3 章：耗时与效率 ----
  if notify['n'] > 0:
    delay_rows = [[b['label'], b['count']] for b in delay['buckets']]
    ch3_delay = (
      '<h3>开始通知延迟分布</h3>'
      f'{_pair_table("延迟区间", "变更量", delay_rows, "无延迟数据。")}'
      + _note(f"可判定样本 {delay['sample']} 条，晚于计划开始 {delay['late']} 条"
              f"（迟到率 {delay['late_rate']}）。")
    )
  else:
    ch3_delay = _note('无可解析的开始通知时间，开始通知延迟分布不可得。')
  if planned['n'] > 0:
    planned_rows = [[planned['n'], hm(planned['p50']),
                     hm(planned['p90']), hm(planned['max'])]]
    ch3_planned = (
      '<h3>计划时长</h3>'
      f'{table(["样本量", "P50", "P90", "最长"], planned_rows)}'
      + _note('计划时长＝计划开始→计划结束；执行时长因群消息常缺实际开始/结束，不作统计。')
    )
  else:
    ch3_planned = _note('变更通知未填写完整计划时间，计划时长不可得。')
  if wow['has_prev']:
    delta = (wow['cur_total'] - wow['prev_total']) if wow['cur_total'] is not None else None
    delta_text = ('—' if delta is None
                  else (f'+{delta}' if delta > 0 else str(delta)))
    ch3_wow = _note(
      f"环比上一周：变更总量 {wow['prev_total']} → {wow['cur_total']}（{delta_text}）。")
  else:
    ch3_wow = _note('上一周无可用变更数据，不做环比。')
  ch3 = (
    '<div class="section" id="sec-3"><h2>3. 耗时与效率</h2>'
    f'{ch3_delay}{ch3_planned}'
    f'{ch3_wow}</div>'
  )

  # ---- 第 4 章：质量与合规 ----
  rules_rows = [[r['title'], r['violations'], r['undetermined'], r['compliant'],
                 _rate_text(r['compliant'], r['compliant'] + r['violations'])]
                for r in comp['rules']]
  match_rows = [[p['label'], p['count']] for p in quality['match']['by']]
  complete_rows = [[c['label'], c['present'], c['missing'], c['missing_rate']]
                   for c in quality['completeness']]
  ch4 = (
    '<div class="section" id="sec-4"><h2>4. 质量与合规</h2>'
    f'{_fig(charts, "chart_park", "图 4　各园区合规率")}'
    '<h3>合规规则命中</h3>'
    f'{table(["规则", "违规", "无法判定", "合规", "合规率"], rules_rows)}'
    + _note('合规率（事件级）＝无任何不合规规则的事件数 / 总事件数；'
            '无法判定的规则不计入不合规。规则可扩展：每新增一条规则自动进入汇总与附录。')
    + '<h3>变更等级与变更操作人职级匹配</h3>'
    + f'{_pair_table("匹配结果", "变更量", match_rows, "无可判定的等级匹配数据。")}'
    + '<h3>字段完整率</h3>'
    + f'{table(["字段", "已填", "缺失", "缺失率"], complete_rows)}'
    + '</div>'
  )

  # ---- 第 5 章：风险与异常 ----
  high_open = risks['high_risk_open']['rows']
  long_open = risks['long_running_open']['rows']
  risk_headers = ["园区", "数据中心", "维护事项", "工单号", "计划开始", "计划结束"]

  def _risk_rows(rows):
    return [[r['园区'], r['数据中心'], r['维护事项'], r['工单号'],
             r['计划开始'], r['计划结束']] for r in rows]

  high_rows = _risk_rows(high_open)
  long_rows = _risk_rows(long_open)
  ch5_high = (
    '<h3>高风险未完成清单</h3>'
    f'{_table_or_note(risk_headers, high_rows, "本期无高风险/紧急的未完成变更。")}'
  )
  ch5_long = (
    '<h3>长期进行中清单</h3>'
    f'{_table_or_note(risk_headers, long_rows, "本期无超期仍未完成的变更。")}'
  )
  ch5 = (
    '<div class="section" id="sec-5"><h2>5. 风险与异常</h2>'
    f'{ch5_high}{ch5_long}'
    + _note('非工作时段＝按计划开始落在周末或 08:00 前 / 18:00 后；'
            '长期进行中＝计划结束时间已过、状态仍为进行中。')
    + '</div>'
  )

  # ---- 第 6 章：变更特征分析 ----
  reason = bn['reason']
  scope = bn['scope']
  reason_rows = [[r['label'], r['count']] for r in reason['rows']]
  scope_rows = [[r['label'], r['count']] for r in scope['rows']]
  ch6_reason = (
    '<h3>变更原因分类</h3>'
    f'{_pair_table("原因类别", "变更量", reason_rows, "无原因分类数据。")}'
    + _note('按变更原因自由文本首命中归类，可归类样本 '
            f'{reason["sample"]} 条。')
  ) if reason['sample'] > 0 else _note('变更通知未填写变更原因，原因分类不可得。')
  ch6_scope = (
    '<h3>影响范围分类</h3>'
    f'{_pair_table("影响范围", "变更量", scope_rows, "无影响范围分类数据。")}'
    + _note(f'按影响范围自由文本首命中归类，可归类样本 {scope["sample"]} 条。')
  ) if scope['sample'] > 0 else _note('变更通知未填写影响范围，范围分类不可得。')
  weekday_rows = [[w['label'], w['count']] for w in bn['by_weekday']]
  ch6 = (
    '<div class="section" id="sec-6"><h2>6. 变更特征分析</h2>'
    f'{_fig(charts, "chart_park_rule", "图 5　园区 × 规则违规分布")}'
    f'{ch6_reason}{ch6_scope}'
    f'{_fig(charts, "chart_hour", "图 6　变更时段分布")}'
    '<h3>按星期分布</h3>'
    f'{_pair_table("星期", "变更量", weekday_rows, "无星期分布数据。")}'
    + _note('时段与星期按计划开始时间归类；违规最集中的园区/规则见上表与图，'
            '作为改进措施的直接依据。')
    + '</div>'
  )

  # ---- 第 7 章：改进措施与跟踪 ----
  imps = result['improvements']
  if imps:
    imp_rows = [[i['title'], i['basis'], i['action']] for i in imps]
    ch7_body = (
      f'{table(["改进措施", "数据依据", "建议动作"], imp_rows)}'
      + _note('改进项由前六章数据确定性生成，每条附数据依据；无依据不出项。'
              '建议纳入下一周跟踪复查。')
    )
  else:
    ch7_body = _note('本期数据未触发需要专项改进的事项。')
  ch7 = f'<div class="section" id="sec-7"><h2>7. 改进措施与跟踪</h2>{ch7_body}</div>'

  # ---- 附录：不合规明细清单 ----
  detail_rows = [[d.get('园区', ''), d.get('数据中心', ''), d.get('工单号', ''),
                  d.get('维护事项', ''), d.get('规则', ''), d.get('明细', ''),
                  d.get('计划开始', ''), d.get('实际结束', ''), d.get('消息时间', '')]
                 for d in comp['detail_rows']]
  appendix_body = (table(['园区', '数据中心', '工单号', '维护事项', '规则', '明细',
                          '计划开始', '实际结束', '消息时间'], detail_rows)
                   if detail_rows else _note('本周无不合规项。'))

  # ---- 目录 ----
  toc = [f'<li><a href="#sec-{no}">{no}. {esc(title)}</a></li>'
         for no, title in _CHAPTERS]
  toc.append(f'<li><a href="#sec-appendix">{esc(_APPENDIX_TITLE)}</a></li>')

  return (
    '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
    f'<title>{esc(_TITLE)}</title></head><body>'
    '<div class="cover">'
    f'<h1>{esc(_TITLE)}</h1>'
    f'<p class="subtitle">{esc(_SCOPE)} · {esc(period_label)}</p>'
    f'<p class="meta"><span class="gen">{esc(generated_at)}</span>　｜　'
    f'报告周期：{esc(window["label"])}　｜　共 {total} 条记录</p>'
    '</div>'
    '<nav class="toc"><p class="toc-title">目录</p><ul>'
    + ''.join(toc) + '</ul></nav>'
    f'{ch1}{ch2}{ch3}{ch4}{ch5}{ch6}{ch7}'
    '<div class="section appendix" id="sec-appendix">'
    f'<h2>{esc(_APPENDIX_TITLE)}</h2>{appendix_body}</div>'
    '</body></html>'
  )


# ---- 通知 / 主流程 ---------------------------------------------------------

async def _notify(task, run, status, final_text: str, error: str) -> None:
  recipients = [task.created_by]
  batch_key = ''
  if status == RunStatus.FAILED and task.created_by == repo.SYSTEM_USER_ID:
    recipients = await repo.alert_user_ids() or [task.created_by]
    batch_key = repo.alert_batch_key()

  if batch_key:
    title = f'{_TITLE}执行失败'
    body = f'「{task.name}」{(final_text or error).strip()[:120]}'
  else:
    title = (f"定时任务「{task.name}」执行"
             f"{'成功' if status == RunStatus.SUCCESS else '失败'}")
    body = (final_text or error).strip()[:80]

  for user_id in recipients:
    await repo.create_notification(
      user_id=user_id, task_id=task.task_id, task_name=task.name, run_id=run.run_id,
      status=status.value, title=title, body=body, batch_key=batch_key,
    )


async def _collect_prev(window: dict) -> list[dict]:
  """取上一周窗口的事件，仅用于环比；任何异常返回 []（不影响本周各维度）。"""
  prev_window = analysis.prev_week_window()
  try:
    start_s = prev_window['start_s'] - _lookback_days() * 86400
    events_all = await collect_events(start_s, prev_window['end_s'])
    return _events_in(events_all, prev_window)
  except Exception as e:                       # noqa: BLE001 — 仅环比降级
    logger.warning('[ChangeNotice] 上一周取数失败（跳过环比）: %s', str(e)[:200])
    return []


async def run_change_compliance_task(task) -> None:
  """跑一期「变更分析报告」（合并版）。**不抛异常**。

  实际编排交给工单流水线（`run_report_workflow`）：工单 13 章 + 3 合规章 + 附录、
  分章解读、出 PDF、落运行记录、发通知全由它统一处理。本模块只通过 `_notice_hook`
  提供合规数据（塞进 `stats['notice']`）与合规两张图。
  """
  await run_report_workflow(task, MERGED_CHANGE_SPEC, stats_hook=_notice_hook)
