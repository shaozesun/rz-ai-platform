"""本机核对每日变更统计（默认只读 DB；`--sync` 才回补群消息）。

用法:
  python -m service.scheduled_task.change_notice.cli --date 2026-11-19
  python -m service.scheduled_task.change_notice.cli --date 2026-11-19 --sync
  python -m service.scheduled_task.change_notice.cli --date 2026-12-02 --parks 惠州 --diag
  python -m service.scheduled_task.change_notice.cli --start 2026-11-18 --end 2026-11-19 \
      --parks 廊坊,平湖AB --out /tmp/change.xlsx
"""

import argparse
import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from service.scheduled_task.change_notice import build, config, parse, workflow, xlsx
from service.scheduled_task.change_notice import source as change_source

_TZ = ZoneInfo('Asia/Shanghai')


def _parse_day(text: str) -> datetime:
  return datetime.strptime(text, '%Y-%m-%d').replace(tzinfo=_TZ)


def _window(args) -> dict:
  if args.start or args.end:
    start = _parse_day(args.start or args.end)
    end = _parse_day(args.end or args.start) if args.end else start
    end = end + timedelta(days=1)
  elif args.date:
    start = _parse_day(args.date)
    end = start + timedelta(days=1)
  else:
    return workflow.today_window()
  return {
    'start': start, 'end': end,
    'start_s': int(start.timestamp()), 'end_s': int(end.timestamp()),
    'key': start.strftime('%Y-%m-%d'), 'label': start.strftime('%Y-%m-%d'),
  }


def _print(rows: list[dict], groups: list[dict]) -> None:
  print(f'共 {len(rows)} 条')
  for group in groups:
    print(f"  {group['park']}: {group['total']} "
          f"({', '.join(f'{k} {v}' for k, v in group['by_type'].items() if v)})")
  for row in rows:
    print(f"- [{row['园区']}/{row['数据中心']}] {row['维护事项']} · {row['变更类型']} · "
          f"{row['执行状态']} · {row['工单号'] or '-'} · 变更操作人 {row['变更操作人'] or '-'}"
          f"（{row['变更操作人等级'] or '-'}） · 计划 {row['计划开始'] or '-'}")


async def _collect(args, window: dict, parks: list[str]) -> list[dict]:
  if args.sync:
    result = await workflow.sync_window(window['start_s'], window['end_s'], parks)
    print(f"回补：写入 {result['saved']} 条，撤回 {result['recalled']} 条，"
          f"失败园区 {result['failed']}")
  return await workflow.collect_events(window['start_s'], window['end_s'], parks or None)


def _diag(window: dict, parks: list[str]) -> None:
  """只读诊断：逐条打印原始消息的发送方/类型/识别格式/是否解析成事件（或丢弃原因）。

  不回补、不写库、不调模型；用来在服务器上核对某天真实的报文结构。
  """
  mapping = config.park_chat_map(parks)
  if not mapping:
    print('未配置 CHANGE_NOTICE_FEISHU_PARK_CHATS')
    return
  chat_to_park = {cid: park for park, cid in mapping.items()}
  messages = change_source.load_messages(
    window['start_s'], window['end_s'], chat_ids=list(chat_to_park))
  print(f"窗口 {window['start']:%Y-%m-%d %H:%M} ~ {window['end']:%Y-%m-%d %H:%M}，"
        f"原始消息 {len(messages)} 条\n")
  for row in messages:
    park = chat_to_park.get(row.get('chat_id') or '', '?')
    sid_type = row.get('sender_id_type') or ''
    raw = row.get('raw') or {}
    msg_type = (raw.get('msg_type') if isinstance(raw, dict) else '') or ''
    interactive = isinstance(raw, dict) and raw.get('msg_type') == 'interactive'
    if interactive:
      text = workflow._card_text(raw) or (row.get('text') or '')
    else:
      text = row.get('text') or ''
    fmt, _header, _status = parse.detect_format(text)
    head = f"[{park}] sender={sid_type or '?'} type={msg_type or '?'} fmt={fmt or '-'}"
    if interactive and park not in workflow._CARD_PARKS:
      verdict = '丢弃：交互卡片园区不在 _CARD_PARKS'
    elif interactive and not text:
      verdict = '丢弃：交互卡片正文取不到'
    elif not fmt:
      verdict = '丢弃：格式无法识别（detect_format 空）'
    else:
      event = parse.parse_message(
        text, row.get('create_time') or 0, park=park, sender=(row.get('sender') or ''))
      if not event:
        verdict = '丢弃：parse_message 返回 None'
      else:
        verdict = (f"OK → dc={event['dc'] or '-'} status={event['status']} "
                   f"ticket={event['ticket_no'] or '-'} title={event['title'] or '-'}")
    print(f'{head} → {verdict}')
    preview = (text or '').replace('\n', ' ').strip()[:50]
    if preview:
      print(f'        原文: {preview}')


def main() -> None:
  parser = argparse.ArgumentParser(description='每日变更统计（本机核对）')
  parser.add_argument('--date', default='', help='自然日 YYYY-MM-DD（缺省今天）')
  parser.add_argument('--start', default='', help='区间起始 YYYY-MM-DD')
  parser.add_argument('--end', default='', help='区间结束 YYYY-MM-DD（含当天）')
  parser.add_argument('--parks', default='', help='园区多选，逗号/顿号分隔')
  parser.add_argument('--sync', action='store_true', help='先回补群消息（默认只读 DB）')
  parser.add_argument('--diag', action='store_true',
                      help='只读诊断：逐条打印发送方/类型/识别格式/解析结果（不回补、不出表）')
  parser.add_argument('--out', default='', help='xlsx 输出路径')
  args = parser.parse_args()

  parks = [p.strip() for p in (args.parks or '').replace('、', ',').split(',') if p.strip()]
  window = _window(args)

  if args.diag:
    _diag(window, parks)
    return

  events = asyncio.run(_collect(args, window, parks))
  rows = build.to_rows(events)
  groups = build.overview(events)
  _print(rows, groups)

  if args.out:
    xlsx.write_workbook(args.out, rows, groups, title='变更统计明细', period=window['label'])
    print(f'已写出 {args.out}')


if __name__ == '__main__':
  main()
