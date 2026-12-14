#!/usr/bin/env python3
"""把挂错 task_id 的报告运行记录归位到「启用」文档（一次性数据修复，非删除、非重跑）。

背景：`scheduled_tasks` 里同一 `template_id` 存在多条 system 文档（历史 4-worker 并发
`ensure` 竞态遗留）。调度器只跑 `enabled=True` 那条、run 写在它的 `task_id` 下；但报告页
旧版「无排序 `find` + `out[template_id]=d` 后写覆盖」有时取到**停用副本**，按它的 task_id
过滤 run 就看不到报告（2026-12 W50 全国/佛山/惠州/重庆故障周报即此因）。

页面已改为「启用优先、再 `_id` 升序」确定性读；本脚本把仍挂在**非启用**文档 `task_id` 下的
run **迁回**该组启用文档。只改归属字段，**不删文档、不重跑、不重算产物**。

判据全部现算（不写死 task_id）：按 `template_id` 分组 → 每组 canonical = `(enabled 优先,
_id 升序)` 最小 → `task_id ∈ 该组 但 != canonical` 的 run 的 `task_id` 改成 canonical。

默认 dry-run，只打印；`--yes` 才写。改后复核命中数（system run 总数应不变）。

用法：
    python deploy/scripts/fix_preset_run_taskids.py          # dry-run
    python deploy/scripts/fix_preset_run_taskids.py --yes    # 真写
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# 找仓库根（含 config/settings.py 的那层）加进 sys.path；容器里脚本在 /tmp、靠
# PYTHONPATH=/app 也能导入，这里找不到就跳过（不报错）。
for _p in Path(__file__).resolve().parents:
  if (_p / 'config' / 'settings.py').exists():
    sys.path.insert(0, str(_p))
    break

from config.mongodb_conn import mongodb_manager  # noqa: E402
from service.scheduled_task import repository as repo  # noqa: E402


async def _plan() -> tuple[list[dict], dict[str, str], int]:
  """返回 (待迁 run 列表, task_id→canonical 映射, system run 总数)。"""
  db = mongodb_manager.db
  docs = await db[repo.TASKS_COLLECTION].find(
    {'created_by': repo.SYSTEM_USER_ID}).to_list(None)

  groups: dict[str, list[dict]] = {}
  for d in docs:
    key = d.get('template_id')
    if key:
      groups.setdefault(key, []).append(d)

  # task_id → 该组应在的 canonical task_id
  canonical_of: dict[str, str] = {}
  for members in groups.values():
    canonical = min(members, key=lambda d: (0 if d.get('enabled') else 1, d.get('_id')))
    cid = canonical.get('task_id')
    if not cid:
      continue
    for m in members:
      if m.get('task_id'):
        canonical_of[m['task_id']] = cid

  system_ids = list(canonical_of.keys())
  cursor = db[repo.RUNS_COLLECTION].find({'task_id': {'$in': system_ids}})
  runs = await cursor.to_list(None)
  pending = [r for r in runs
             if canonical_of.get(r.get('task_id')) not in (None, r.get('task_id'))]
  return pending, canonical_of, len(runs)


async def main() -> int:
  yes = '--yes' in sys.argv[1:]
  pending, canonical_of, total = await _plan()

  print(f'system run 总数：{total}')
  print(f'需要归位的 run：{len(pending)} 条')
  for r in pending:
    frm = r.get('task_id')
    to = canonical_of.get(frm)
    print(f'  run_id={r.get("run_id") or r.get("_id")} | {r.get("preset_key") or ""} | '
          f'期 {r.get("period_key") or ""} | {frm} → {to}')

  if not pending:
    print('无需改动')
    return 0
  if not yes:
    print('\n以上为 dry-run；确认无误后加 --yes 真正执行')
    return 0

  coll = mongodb_manager.db[repo.RUNS_COLLECTION]
  changed = 0
  for r in pending:
    to = canonical_of.get(r.get('task_id'))
    res = await coll.update_one({'_id': r['_id']}, {'$set': {'task_id': to}})
    changed += res.modified_count

  print(f'\n已更新 {changed} 条 run 的 task_id')
  # 复核：再算一次，应为 0
  remain, _, total2 = await _plan()
  print(f'复核：system run 总数 {total2}（应不变），仍待归位 {len(remain)} 条（应为 0）')
  return 0 if not remain and total2 == total else 1


if __name__ == '__main__':
  try:
    sys.exit(asyncio.run(main()))
  finally:
    mongodb_manager.close()
