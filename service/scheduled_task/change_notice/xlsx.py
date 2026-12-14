"""每日变更统计 → xlsx（变更统计明细 + 统计概览）。

样式对齐平台报告色板（与 `compliance/xlsx.py` 同一套）：表头浅蓝底 + 深蓝字、
横向细线、首行冻结、列宽按内容。0 行也出完整表头。

`page=True` 为页面导出模式：明细多一列「等级匹配」，变更类型 / 执行状态 /
等级匹配三列按值填底色（与页面胶囊同一套色）；默认（定时预设 / 对话 /
CLI）仍是 14 列、无底色。
"""

import io
import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.chart import BarChart, DoughnutChart, Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from service.scheduled_task.change_notice.build import (
  COLUMNS, GROUPED_COLUMNS, MATCH_COLUMN, MULTI_COLUMN, PAGE_COLUMNS, STATUS_ORDER,
  TYPE_ORDER, group_view,
)

DETAIL_SHEET = '变更统计明细'
OVERVIEW_SHEET = '统计概览'

# 重点列底色（与 ChangeNoticePage 的胶囊/色条同色系，浅底深字保证可读）
_TONE_FILLS = {
  '变更类型': {
    '临时新增紧急变更': 'FBE3E4',
    '高风险变更': 'FDF0E2',
    '中风险变更': 'E7F0F9',
    '低风险变更': 'E8F1FB',
    '未标注': 'F1F3F5',
  },
  '执行状态': {'已完成': 'E6F4EC', '进行中': 'E8F1FB', '已取消': 'F1F3F5'},
  MATCH_COLUMN: {'符合': 'E6F4EC', '不符合': 'FBE3E4', '无法判定': 'F1F3F5'},
  MULTI_COLUMN: {'符合': 'E6F4EC', '不符合': 'FBE3E4', '未注明': 'F1F3F5'},
}
_FILL_CACHE: dict[str, PatternFill] = {}


def _fill(code: str) -> PatternFill:
  fill = _FILL_CACHE.get(code)
  if fill is None:
    fill = _FILL_CACHE[code] = PatternFill('solid', fgColor=code)
  return fill


_HEAD_FILL = PatternFill('solid', fgColor='EAF1FA')
_HEAD_FONT = Font(color='134B70', bold=True, size=10)
_TITLE_FONT = Font(color='134B70', bold=True, size=13)
_BODY_FONT = Font(size=10)
_THIN = Side(style='thin', color='DBE7F3')
_BORDER = Border(bottom=_THIN)
_WRAP_TOP = Alignment(vertical='top', wrap_text=True)
_CENTER = Alignment(horizontal='center', vertical='center')

_WIDTHS = {
  '园区': 8, '数据中心': 10, '变更类型': 16, '维护事项': 40, '执行状态': 10,
  '计划开始': 18, '计划结束': 18, '实际开始': 18, '实际结束': 18,
  '工单号': 30, '变更等级': 10, '变更操作人': 18, '变更操作人等级': 12,
  MATCH_COLUMN: 12, MULTI_COLUMN: 12, '消息时间': 20, '合计': 8,
}
_CENTER_COLUMNS = {'园区', '数据中心', '变更类型', '执行状态', '变更等级',
                   '变更操作人等级', MATCH_COLUMN, MULTI_COLUMN, '合计'}
_CENTER_COLUMNS.update(TYPE_ORDER)
_CENTER_COLUMNS.update(STATUS_ORDER)


def _width_for(name: str) -> float:
  return _WIDTHS.get(name, min(30, max(12, len(name) * 2 + 4)))


def _apply_width(ws, index: int, name: str) -> None:
  letter = get_column_letter(index)
  current = ws.column_dimensions[letter].width
  width = _width_for(name)
  if current is None or current < width:
    ws.column_dimensions[letter].width = width


def _write_title(ws, text: str, row: int = 1, ncol: int = 0) -> int:
  if not text:
    return row
  cell = ws.cell(row=row, column=1, value=text)
  cell.font = _TITLE_FONT
  if ncol > 1:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncol)
    cell.alignment = Alignment(horizontal='center', vertical='center')
  ws.row_dimensions[row].height = 26
  return row + 1


def _write_header(ws, columns, row: int) -> None:
  for i, name in enumerate(columns, 1):
    cell = ws.cell(row=row, column=i, value=name)
    cell.fill = _HEAD_FILL
    cell.font = _HEAD_FONT
    cell.alignment = _CENTER
    cell.border = _BORDER
    _apply_width(ws, i, name)


def _write_rows(ws, columns, rows: list[dict], start_row: int, tones: bool = False,
                start_col: int = 1) -> int:
  row = start_row
  for data in rows:
    for i, name in enumerate(columns, start_col):
      value = data.get(name, '')
      cell = ws.cell(row=row, column=i, value='' if value is None else value)
      cell.font = _BODY_FONT
      cell.border = _BORDER
      cell.alignment = _CENTER if name in _CENTER_COLUMNS else _WRAP_TOP
      if tones:
        code = _TONE_FILLS.get(name, {}).get(str(cell.value))
        if code:
          cell.fill = _fill(code)
    row += 1
  return row


def _overview_rows(groups: list[dict]) -> list[dict]:
  rows = []
  for group in groups:
    row = {'园区': group.get('park', ''), '合计': group.get('total', 0)}
    row.update({k: v for k, v in (group.get('by_type') or {}).items()})
    row.update({k: v for k, v in (group.get('by_status') or {}).items()})
    rows.append(row)
  return rows


# ── 按园区分块 + 数据中心分组的推送/演示版式 ──────────────────────────
# 所有园区合并在一张 sheet：园区标题整行合并、深底白字、按园区轮换配色；园区内再按
# 数据中心分组（浅底小标题）。明细去掉「园区 / 数据中心」两列（已在标题里体现），
# 避免每行重复。明细列与主报告一致，重点列仍按值填底色。
_GROUP_DETAIL_COLUMNS = GROUPED_COLUMNS
_PARK_HEADER_COLORS = (
  '2A6F97', '2A9D6E', 'D98C2A', '7D3C98', 'C0392B', '1F8A70', '2C3E50', 'B9770E',
)
_DC_COLUMN = '数据中心'
_DC_NUM = re.compile(r'(\d+)')


def _natural_key(name: str):
  """数据中心自然序：A1 < A2 < A3 < A10 < B1M1（数字段按数值比较，不按字符串）。"""
  parts = []
  for seg in _DC_NUM.split(str(name)):
    if seg.isdigit():
      parts.append((0, int(seg)))
    else:
      parts.append((1, seg))
  return parts


def _group_by_park_dc(rows: list[dict]) -> dict[str, dict[str, list[dict]]]:
  parks: dict[str, dict[str, list[dict]]] = {}
  for data in rows:
    park = (data.get('园区') or '未标注园区').strip()
    dc = (data.get('数据中心') or '未标注').strip()
    parks.setdefault(park, {}).setdefault(dc, []).append(data)
  return parks


def _overview_from_rows(rows: list[dict]) -> list[dict]:
  parks: dict[str, dict] = {}
  for data in rows:
    park = (data.get('园区') or '未标注园区').strip()
    slot = parks.setdefault(park, {
      '园区': park, '合计': 0, **{t: 0 for t in TYPE_ORDER},
      **{s: 0 for s in STATUS_ORDER},
    })
    slot['合计'] += 1
    kind = data.get('变更类型') or '未标注'
    slot[kind] = slot.get(kind, 0) + 1
    status = data.get('执行状态') or ''
    slot[status] = slot.get(status, 0) + 1
  return [parks[p] for p in sorted(parks)]


def _add_overview_charts(ws, ov_rows: list[dict], header_row: int, last_row: int,
                         ncols: int) -> None:
  """在「统计概览」右侧加三张原生图表（堆叠柱 / 环形占比 / 单量柱），图上不加数据标签。"""
  if not ov_rows or last_row <= header_row:
    return
  cat = Reference(ws, min_col=1, min_row=header_row + 1, max_row=last_row)
  anchor = get_column_letter(ncols + 2)

  # ① 各园区变更类型分布（堆叠柱）
  types = BarChart()
  types.type = 'col'
  types.grouping = 'stacked'
  types.overlap = 100
  types.title = '各园区变更类型分布'
  types.add_data(Reference(ws, min_col=2, max_col=1 + len(TYPE_ORDER),
                           min_row=header_row, max_row=last_row), titles_from_data=True)
  types.set_categories(cat)
  types.width = 16
  types.height = 8
  ws.add_chart(types, f'{anchor}1')

  # ② 执行状态占比（环形）：先写一张状态累计小表，再据此出图
  r0 = last_row + 2
  ws.cell(row=r0, column=1, value='执行状态')
  ws.cell(row=r0, column=2, value='合计')
  for i, status in enumerate(STATUS_ORDER, 1):
    ws.cell(row=r0 + i, column=1, value=status)
    ws.cell(row=r0 + i, column=2,
            value=sum(int(r.get(status, 0) or 0) for r in ov_rows))
  ring = DoughnutChart()
  ring.title = '执行状态占比'
  ring.add_data(Reference(ws, min_col=2, min_row=r0,
                          max_row=r0 + len(STATUS_ORDER)), titles_from_data=True)
  ring.set_categories(Reference(ws, min_col=1, min_row=r0 + 1,
                                max_row=r0 + len(STATUS_ORDER)))
  ring.width = 16
  ring.height = 8
  ws.add_chart(ring, f'{anchor}19')

  # ③ 各园区变更单量（柱）
  total = BarChart()
  total.type = 'col'
  total.title = '各园区变更单量'
  total.add_data(Reference(ws, min_col=ncols, max_col=ncols,
                           min_row=header_row, max_row=last_row), titles_from_data=True)
  total.set_categories(cat)
  total.width = 16
  total.height = 8
  ws.add_chart(total, f'{anchor}37')


def _build_grouped_workbook(rows: list[dict], title: str = '',
                            period: str = '') -> Workbook:
  """所有园区一张 sheet：园区色块标题 + 数据中心首列纵向合并 + 统计概览。

  园区用整行色带来分隔；园区内按数据中心分组时不再另起横轴小标题，而是把
  **第一列纵向合并**成该数据中心的名称（去前缀、只留具体名称）。
  """
  wb = Workbook()
  ws = wb.active
  ws.title = DETAIL_SHEET
  rows = [group_view(r) for r in rows]
  cols = (_DC_COLUMN, *_GROUP_DETAIL_COLUMNS)
  detail_cols = _GROUP_DETAIL_COLUMNS
  ncol = len(cols)

  head_text = f'{title or DETAIL_SHEET} · {period}' if period else (title or DETAIL_SHEET)
  header_row = _write_title(ws, head_text, 1, ncol)
  _write_header(ws, cols, header_row)
  ws.freeze_panes = f'A{header_row + 1}'
  for i, name in enumerate(cols, 1):
    _apply_width(ws, i, name)

  row = header_row + 1
  parks = _group_by_park_dc(rows)
  order = sorted(parks, key=lambda p: (-sum(len(v) for v in parks[p].values()), p))
  for idx, park in enumerate(order):
    dcs = parks[park]
    total = sum(len(v) for v in dcs.values())
    color = _PARK_HEADER_COLORS[idx % len(_PARK_HEADER_COLORS)]
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncol)
    band = ws.cell(row=row, column=1, value=f'{park}（共 {total} 条）')
    band.fill = _fill(color)
    band.font = Font(color='FFFFFF', bold=True, size=12)
    band.alignment = Alignment(vertical='center', horizontal='center')
    ws.row_dimensions[row].height = 22
    row += 1
    for dc in sorted(dcs, key=_natural_key):
      items = dcs[dc]
      first = row
      row = _write_rows(ws, detail_cols, items, row, tones=True, start_col=2)
      last = row - 1
      # 单条变更时 first==last：单格合并会被 Excel 判为「已损坏」，只跨多行才合并
      if last > first:
        ws.merge_cells(start_row=first, start_column=1, end_row=last, end_column=1)
      cell = ws.cell(row=first, column=1, value=dc)
      cell.font = _BODY_FONT
      cell.alignment = _CENTER
      for r in range(first, last + 1):
        ws.cell(row=r, column=1).border = _BORDER

  overview = wb.create_sheet(OVERVIEW_SHEET)
  overview_columns = ('园区', *TYPE_ORDER, *STATUS_ORDER, '合计')
  head = _write_title(overview, f'统计概览 · {period}' if period else '统计概览',
                      ncol=len(overview_columns))
  _write_header(overview, overview_columns, head)
  ov_rows = _overview_from_rows(rows)
  _write_rows(overview, overview_columns, ov_rows, head + 1)
  overview.freeze_panes = f'A{head + 1}'
  _add_overview_charts(overview, ov_rows, head, head + len(ov_rows),
                       len(overview_columns))
  return wb


def _build_workbook(rows: list[dict], groups: list[dict],
                    title: str = '', period: str = '', *, page: bool = False) -> Workbook:
  """明细 + 概览两张 sheet。`page=True`：多一列等级匹配、重点列填底色。"""
  wb = Workbook()
  columns = PAGE_COLUMNS if page else COLUMNS
  detail_rows = rows
  if page:
    detail_rows = [{**r, MATCH_COLUMN: r.get(MATCH_COLUMN, r.get('__match', ''))}
                   for r in rows]

  detail = wb.active
  detail.title = DETAIL_SHEET
  header_row = _write_title(detail, f'{title or DETAIL_SHEET} · {period}' if period else title)
  _write_header(detail, columns, header_row)
  _write_rows(detail, columns, detail_rows, header_row + 1, tones=page)
  detail.freeze_panes = f'A{header_row + 1}'

  overview = wb.create_sheet(OVERVIEW_SHEET)
  overview_columns = ('园区', *TYPE_ORDER, *STATUS_ORDER, '合计')
  head = _write_title(overview, f'统计概览 · {period}' if period else '统计概览')
  _write_header(overview, overview_columns, head)
  _write_rows(overview, overview_columns, _overview_rows(groups), head + 1)
  overview.freeze_panes = f'A{head + 1}'
  return wb


def write_workbook(path: str | Path, rows: list[dict], groups: list[dict],
                   title: str = '', period: str = '') -> Path:
  """定时预设 / 对话 / CLI 用：14 列明细 + 概览，返回落盘路径（行为不变）。"""
  wb = _build_workbook(rows, groups, title, period)
  target = Path(path)
  target.parent.mkdir(parents=True, exist_ok=True)
  wb.save(target)
  return target


def to_bytes(rows: list[dict], groups: list[dict],
             title: str = '', period: str = '', *, page: bool = False) -> bytes:
  """页面导出用：不落盘，直接返回 xlsx 字节流。"""
  buf = io.BytesIO()
  _build_workbook(rows, groups, title, period, page=page).save(buf)
  return buf.getvalue()


def to_bytes_grouped(rows: list[dict], title: str = '', period: str = '') -> bytes:
  """推送/演示用：按园区分块（园区色带）+ 数据中心分组，单 sheet + 概览。"""
  buf = io.BytesIO()
  _build_grouped_workbook(rows, title, period).save(buf)
  return buf.getvalue()
