"""变更统计图片 HTML 自检（纯 assert、不调 WeasyPrint）：园区色带 colspan、
数据中心 rowspan、分组 10 列明细、固定列宽 + 表头重复、计划时间回落实际、按值底色、空态文案。"""

from service.scheduled_task.change_notice import png, xlsx


def _rows() -> list[dict]:
  def row(dc, kind, status, item, ticket, level='初级'):
    return {'园区': '廊坊园区', '数据中心': dc, '变更类型': kind, '维护事项': item,
            '执行状态': status, '计划开始': '2026-11-27 09:00',
            '计划结束': '2026-11-27 12:00', '实际开始': '', '实际结束': '',
            '工单号': ticket, '变更等级': '低风险', '变更操作人': '张三',
            '变更操作人等级': level, '消息时间': '2026-11-27 08:50'}
  return [
    row('A1', '高风险变更', '已完成', '冷塔维护', 'T-1'),
    row('A1', '低风险变更', '进行中', 'UPS 检修', 'T-2'),
    row('A2', '临时新增紧急变更', '已取消', '门禁调试', 'T-3'),
  ]


def test_basic():
  html = png.build_html(_rows(), title='变更统计明细', period='2026-11-27')
  # 园区色带整行合并 11 列（数据中心 + 10 明细列）
  assert 'colspan="11"' in html, '园区色带应横跨 11 列'
  assert '廊坊园区（共 3 条）' in html, '园区色带文案'
  # 数据中心 A1 两条 → rowspan=2
  assert 'rowspan="2"' in html, 'A1 应纵向合并两行'
  # 固定列宽 + 表头重复结构（防「超长维护事项顶乱整表」回归）
  assert '<colgroup>' in html, '应有 colgroup 固定列宽'
  assert html.count('<col ') == len(png._COL_TITLES), 'col 数应等于列数'
  assert '<thead>' in html and '</thead>' in html, '表头应在 thead 内'
  assert '<tbody>' in html and '</tbody>' in html, '明细应在 tbody 内'
  assert 'table-layout: fixed' in png._EXTRA_CSS, '表格固定布局'
  assert 'table-header-group' in png._EXTRA_CSS, '跨页重复表头'
  # 10 列明细头
  assert all(c in html for c in xlsx._GROUP_DETAIL_COLUMNS), '应有全部明细列'
  assert '数据中心' in html
  assert '等级匹配' in html, '应有等级匹配列'
  # 去掉的列不再出现
  for gone in ('消息时间', '实际开始', '实际结束', '工单号'):
    assert gone not in html, f'不应再有列 {gone}'
  # 按值底色
  assert 'background:#FDF0E2;' in html, '高风险变更底色'
  assert 'background:#E6F4EC;' in html, '已完成底色 / 符合底色'
  # 等级匹配值：高风险+初级=不符合，低风险+初级=符合
  assert '不符合' in html and '符合' in html, '应算出等级匹配值'
  assert 'background:#FBE3E4;' in html, '不符合底色'
  # 标题 / meta / 空态 / 园区色带居中（防回归）
  assert 'h1.title { text-align: center; }' in png._EXTRA_CSS, '标题应居中'
  assert 'div.meta { text-align: center; }' in png._EXTRA_CSS, 'meta 应居中'
  assert 'div.empty { text-align: center; }' in png._EXTRA_CSS, '空态应居中'
  band_css = png._EXTRA_CSS.split('td.band', 1)[1].split('}', 1)[0]
  assert 'text-align: center' in band_css, '园区色带应居中'


def test_fallback_actual():
  """计划开始/结束缺失时回落实际开始/结束。"""
  rows = [{'园区': '廊坊园区', '数据中心': 'A1', '变更类型': '低风险变更',
           '维护事项': 'UPS 检修', '执行状态': '已完成',
           '计划开始': '', '计划结束': '', '实际开始': '2026-11-27 10:00',
           '实际结束': '2026-11-27 15:30', '工单号': 'T-9',
           '变更等级': '低风险', '变更操作人': '张三', '变更操作人等级': '初级',
           '消息时间': '2026-11-27 09:50'}]
  html = png.build_html(rows, title='变更统计明细', period='2026-11-27')
  assert '2026-11-27 10:00' in html, '计划开始应回落实际开始'
  assert '2026-11-27 15:30' in html, '计划结束应回落实际结束'


def test_match_value():
  """实时行带 __match 直接用；快照行无 __match 时现算。"""
  base = {'园区': '廊坊园区', '数据中心': 'A1', '变更类型': '未标注',
          '维护事项': '调试', '执行状态': '进行中', '计划开始': '2026-11-27 09:00',
          '计划结束': '', '实际开始': '', '实际结束': '', '工单号': 'T-x',
          '变更等级': '', '变更操作人': '李四', '变更操作人等级': ''}
  html = png.build_html([dict(base)], title='变更统计明细', period='2026-11-27')
  assert '无法判定' in html, '未标注类型应判无法判定'
  live = dict(base, **{'__match': '符合'})
  html_live = png.build_html([live], title='变更统计明细', period='2026-11-27')
  assert '符合' in html_live, '实时行应直接用已算好的 __match'


def test_empty():
  html = png.build_html([], title='变更统计明细', period='2026-11-27')
  assert '本日无变更记录' in html, '空态文案'


def test_combine():
  """分析图 + 明细表纵向拼接：等宽、白底、留白，宽取较窄那张。"""
  import io

  from PIL import Image

  from service.scheduled_task.change_notice import charts

  def png_bytes(w, h, color):
    buf = io.BytesIO()
    Image.new('RGB', (w, h), color).save(buf, format='PNG')
    return buf.getvalue()

  out = charts.combine_to_bytes(png_bytes(400, 200, 'red'),
                                png_bytes(800, 600, 'blue'), gap=20)
  im = Image.open(io.BytesIO(out))
  # 宽取较窄的 400；表 800×600 → 缩到 400×300；总高 200 + 20 + 300 = 520
  assert im.size == (400, 520), f'拼图尺寸不对：{im.size}'
  assert im.getpixel((0, 0))[:3] == (255, 0, 0), '上图为分析图'
  assert im.getpixel((0, 300))[:3] == (0, 0, 255), '下图为明细表'


def main():
  test_basic()
  test_fallback_actual()
  test_match_value()
  test_empty()
  test_combine()
  print('变更统计图片 self-check 通过')


if __name__ == '__main__':
  main()
