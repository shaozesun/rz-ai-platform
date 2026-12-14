"""安防平台本机核对（发真实请求，不连库）。

用法:
  # 逐能力连通性检查（打印 instance / total）
  SECURITY_INSTANCES='[{"name":"平湖A1","base_url":"https://192.168.10.240/artemis",
    "app_key":"...","app_secret":"..."}]' \\
    python -m service.query.security.cli --check

  # 多实例时显式指定园区
  python -m service.query.security.cli --check --instance 平湖A1

  # 抓拍某监控点（落盘一张可打开的图片）
  python -m service.query.security.cli --snapshot "A1东门摄像头" --instance 平湖A1

  # 抓拍并按问题做视觉分析
  python -m service.query.security.cli --analyze "A1东门摄像头" --question "门口有没有人"

抓拍/分析会把图落到会话目录 `{thread}/security/`（thread_id=security-cli），
打印可访问的 URL 与本地路径。
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from core.agent.user_context import set_current_thread_id
from service.query.security import client

# 列表查询能力 → 中文名（--check 逐条核对）
_CHECK_CAPS = (
  ('security.query_door_events', '门禁事件'),
  ('security.query_doors', '门禁点'),
  ('security.query_acs_devices', '门禁设备'),
  ('security.query_elevator_events', '梯控事件'),
  ('security.query_persons', '人员'),
  ('security.query_orgs', '组织'),
  ('security.query_regions', '区域'),
  ('security.query_cameras', '监控点'),
)
_THREAD = 'security-cli'


def _base_params(args) -> dict:
  params = {'page_no': '1', 'page_size': '5'}
  if args.instance:
    params['instance'] = args.instance
  return params


def _local_path(artifact: dict) -> str:
  """由产物名反推会话目录下的本地路径（便于直接打开核对）。"""
  from core.sandbox.datasets import thread_dir
  return str(thread_dir(_THREAD) / 'security' / str(artifact.get('name') or ''))


async def _check(args) -> int:
  failures = 0
  for cap, label in _CHECK_CAPS:
    try:
      out = await client.call(cap, _base_params(args))
      print(
        f"[OK] {cap:<38} {label}  instance={out.get('instance')}  "
        f"total={out.get('total')}  本页={len(out.get('records') or [])}"
      )
    except Exception as e:  # noqa: BLE001 —— 单条失败不阻断其余
      failures += 1
      print(f"[!!] {cap:<38} {label}  失败：{e}")
  print(f"\n完成：{len(_CHECK_CAPS) - failures}/{len(_CHECK_CAPS)} 成功")
  return failures


async def _snapshot(args) -> int:
  set_current_thread_id(_THREAD)
  params = {'camera': args.snapshot}
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.capture_camera_snapshot', params)
  artifact = (out.get('artifacts') or [{}])[0]
  print(f"抓拍成功：{out.get('camera')} -> {artifact.get('name')} "
        f"（{artifact.get('size')} 字节）")
  print(f"URL：{artifact.get('url')}")
  print(f"本地：{_local_path(artifact)}")
  return 0


async def _analyze(args) -> int:
  set_current_thread_id(_THREAD)
  params = {
    'camera': args.analyze,
    'question': args.question or '请描述画面里的内容。',
  }
  if args.instance:
    params['instance'] = args.instance
  out = await client.call('security.analyze_camera_snapshot', params)
  print(f"监控点：{out.get('camera')}")
  print(f"问题：{out.get('question')}")
  print(f"结论：{out.get('answer')}")
  for art in out.get('artifacts') or []:
    print(f"图片：{art.get('url')}")
    print(f"本地：{_local_path(art)}")
  return 0


def main() -> None:
  parser = argparse.ArgumentParser(description='安防平台本机核对')
  group = parser.add_mutually_exclusive_group(required=True)
  group.add_argument('--check', action='store_true', help='逐能力发真实请求')
  group.add_argument('--snapshot', metavar='CAMERA', help='抓拍指定监控点')
  group.add_argument('--analyze', metavar='CAMERA', help='抓拍并按 --question 做视觉分析')
  parser.add_argument('--instance', default='', help='园区/地点名（多实例必填）')
  parser.add_argument('--question', default='', help='--analyze 的问题')
  args = parser.parse_args()

  if args.check:
    sys.exit(1 if asyncio.run(_check(args)) else 0)
  if args.snapshot:
    sys.exit(asyncio.run(_snapshot(args)))
  sys.exit(asyncio.run(_analyze(args)))


if __name__ == '__main__':
  main()
