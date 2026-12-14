#!/usr/bin/env python3
"""一次性把「变更预报」「变更统计」两份 xlsx 推到变更通报测试群（真实数据，在服务器跑）。

背景：定时预设 `change_forecast__all__progress`(11:00)/`__daily`(19:00) 会自动推，但没有
「立即推一次」的入口。本脚本复用 `change_forecast.workflow` 的生成与发送函数，在 backend
容器内当场生成并推送，用于验证交付效果。

安全点：脚本用**独立 REST `lark.Client`**（只发消息、**不连 WS**）注入
`service.feishu.client._api_client`，与容器内正在跑的机器人 WS 不冲突（双 WS 会让飞书把
群消息随机分派到两条连接）。**不调用 `feishu_client.start()`**（那会建 leader 循环 + WS）。

用法（在 backend 容器里跑）：

    docker cp deploy/scripts/push_change_files.py rz-backend:/tmp/
    docker exec -w /app rz-backend python /tmp/push_change_files.py --which forecast  # 只推预报
    docker exec -w /app rz-backend python /tmp/push_change_files.py --which stats     # 只推统计
    docker exec -w /app rz-backend python /tmp/push_change_files.py --which both      # 两个都推

退出码：0 成功；1 未配置 `CHANGE_FORECAST_PUSH_CHAT_ID`。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 既支持「仓库内直接跑」，也支持 docker cp 到 /tmp 后用 `-w /app` 跑。
for _root in (Path.cwd(), Path(__file__).resolve().parent.parent.parent):
  if (_root / 'service').is_dir() and str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

from config.settings import settings  # noqa: E402
from service.feishu import client as feishu_client  # noqa: E402
from service.scheduled_task.change_forecast import config, workflow  # noqa: E402


def _rest_client():
  """只发 REST、不连 WS 的飞书客户端（与 `client.start()` 里建的是同一类型）。"""
  import lark_oapi as lark

  return (
    lark.Client.builder()
    .app_id(settings.LARK_APP_ID)
    .app_secret(settings.LARK_APP_SECRET)
    .build()
  )


async def _main(which: str, chats: list[str]) -> int:
  if not chats:
    print('未配置 CHANGE_FORECAST_PUSH_CHAT_ID，退出')
    return 1
  print(f'目标群: {", ".join(chats)}')
  # 注入 REST 客户端，让 create_file 复用同一条发送链路（不启动 WS）。
  feishu_client._api_client = _rest_client()
  # 预报取数走统一平台层（mgmt 能力），需先按开关注册平台（正常启动时由 lifespan 完成）。
  from service.query.bootstrap import register_enabled_platforms

  register_enabled_platforms()

  if which in ('forecast', 'both'):
    full = await workflow.generate_snapshot()
    payload = await workflow._push_forecast(chats, full)
    print(f'变更预报已推送 total={payload.get("total")} date={payload.get("day")} '
          f'pushed={payload.get("pushed")} failed={payload.get("failed")}')

  if which in ('stats', 'both'):
    stats = await workflow._push_change_stats(chats)
    print(f'变更统计已推送 rows={stats["rows"]} label={stats["label"]} '
          f'pushed={stats.get("pushed")} failed={stats.get("failed")}')

  return 0


if __name__ == '__main__':
  ap = argparse.ArgumentParser(description='把变更预报/变更统计 xlsx 推到变更通报测试群')
  ap.add_argument('--which', choices=['forecast', 'stats', 'both'], default='both')
  ap.add_argument('--chat', default='',
                  help='只推指定群（逗号分隔 chat_id）；留空=配置里的全部群')
  args = ap.parse_args()
  chats = [c.strip() for c in args.chat.split(',') if c.strip()] or config.push_chat_ids()
  sys.exit(asyncio.run(_main(args.which, chats)))
