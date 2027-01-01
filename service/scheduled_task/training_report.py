"""One shared training analysis per calendar week, month or year, using confirmed business rules."""
import asyncio
import json
import hashlib
import logging
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from config.settings import settings
from config.mongodb_conn import mongodb_manager
from models.scheduled_task import RunStatus
from service.channels.leader import LeaderLock
from service.scheduled_task import repository as repo
from service.query.training.summary import collect, list_plans, reporting_week, window

KEY = 'training__langfang_ops__weekly'
YEAR_KEY = 'training__nationwide__yearly'
YEAR_CRON = '0 5 1 1 *'
YEAR_NAME = '培训统计 · 全国 · 每年'
MONTH_KEY = 'training__nationwide__monthly'
MONTH_CRON = '0 7 1 * *'
MONTH_NAME = '培训统计 · 全国 · 每月'
PREFIX = 'training__'
CRON = '0 6 * * 1'
NAME = '培训统计 · 全国各园区 · 每周' if settings.TRAINING_SCOPE_ID == 'nationwide' else ('培训统计 · 廊坊润泽园区 · 每周' if settings.TRAINING_DEPARTMENTS_FILE else '培训统计 · 廊坊运维部 · 每周')
logger = logging.getLogger(__name__)
_refresh_task = None


def training_revision():
    """Fingerprint shipped training code and scope, independent of Git availability."""
    root = Path(__file__).resolve().parents[2]
    files = [Path(__file__), *sorted((root / 'service/query/training').glob('*.py'))]
    digest = hashlib.sha256()
    for path in files:
        if not path.name.startswith('test_'):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    digest.update(json.dumps([settings.TRAINING_SCOPE_ID, settings.TRAINING_CATEGORY_ID,
                             settings.TRAINING_SCOPE_LABEL, settings.TRAINING_ROSTER_HIDDEN_NAMES,
                             settings.TRAINING_YEARLY_HIDDEN_NAMES], ensure_ascii=False).encode())
    if settings.TRAINING_DEPARTMENTS_FILE:
        digest.update(Path(settings.TRAINING_DEPARTMENTS_FILE).read_bytes())
    return digest.hexdigest()


def start_version_refresh(task):
    global _refresh_task
    if task is None or not settings.TRAINING_REPORT_ENABLED:
        return
    async def refresh():
        try:
            await run_training_task(task, refresh_if_changed=True)
        except Exception:
            logger.exception('培训版本更新后重新生成上周报告失败，下次启动重试')
    _refresh_task = asyncio.create_task(refresh())


async def shutdown_version_refresh():
    if _refresh_task and not _refresh_task.done():
        _refresh_task.cancel()
        try:
            await _refresh_task
        except asyncio.CancelledError:
            pass


async def ensure_task(*, monthly=False, yearly=False):
    lock = LeaderLock('training:preset-ensure', ttl=60)
    if not lock.try_acquire():
        return None
    try:
        if not settings.TRAINING_REPORT_ENABLED:
            await repo.disable_stale_system_tasks([], prefix=PREFIX)
            return None
        task = await repo.ensure_system_task(KEY, name=NAME,
            description='分析上周培训及考试合格情况，追溯报告周内补考的首考与历次补考不合格名单。',
            cron_expr=CRON, prompt='按同一培训周及考试合格口径生成培训周报。', task_mode='normal')
        schedules = {KEY: CRON}
        if settings.TRAINING_DEPARTMENTS_FILE and settings.TRAINING_SCOPE_ID == 'nationwide':
            month_task = await repo.ensure_system_task(
                MONTH_KEY, name=MONTH_NAME, description='全国培训月报，统计上一个完整自然月。',
                cron_expr=MONTH_CRON, prompt='生成上月全国培训统计及近六个月趋势。', task_mode='normal')
            schedules[MONTH_KEY] = MONTH_CRON
            year_task = await repo.ensure_system_task(
                YEAR_KEY, name=YEAR_NAME, description='全国培训年报，统计上一个完整自然年。',
                cron_expr=YEAR_CRON, prompt='生成全国培训年度分析报告。', task_mode='normal')
            schedules[YEAR_KEY] = YEAR_CRON
            if yearly:
                task = year_task
            elif monthly:
                task = month_task
        elif monthly or yearly:
            raise ValueError('月报和年报需要全国培训部门配置')
        await repo.enable_system_tasks(schedules)
        await repo.disable_duplicate_system_tasks(list(schedules))
        return await repo.get_task(task.task_id)
    finally:
        lock.release()


def publish_training_files(folder, filename, data, temporary_review):
    """Publish the dialog only when this render produced long detail lists."""
    source = folder / 'training-source.json'
    temporary_source = source.with_suffix('.json.tmp')
    temporary_source.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary_source.chmod(0o600)
    artifacts = [filename, source.name]
    review = folder / 'training-review.json'
    if temporary_review.exists():
        temporary_review.chmod(0o600)
        temporary_review.replace(review)
        artifacts.append(review.name)
    else:
        review.unlink(missing_ok=True)
    temporary_source.replace(source)
    (folder / (filename + '.tmp')).replace(folder / filename)
    return artifacts


async def run_training_task(task, *, now: datetime | None = None, snapshot: dict | None = None,
                            refresh_existing: bool = False, refresh_if_changed: bool = False, cache_dir=None, preview=False):
    if task.template_id not in (KEY, MONTH_KEY, YEAR_KEY):
        raise ValueError('Unsupported training report scope')
    monthly = task.template_id == MONTH_KEY
    yearly = task.template_id == YEAR_KEY
    if yearly:
        from service.query.training.yearly import year_window, TZ
        if settings.TRAINING_SCOPE_ID != 'nationwide' or not settings.TRAINING_DEPARTMENTS_FILE:
            raise ValueError('年报需要全国培训部门配置')
        start, end = year_window(now or datetime.now(TZ), preview)
        period_key = str(start.year) + ('-preview' if preview else '')
        period_label = f'{start.year} 年' + ('（预览）' if preview else '')
    elif monthly:
        from service.query.training.monthly import shift, TZ
        if settings.TRAINING_SCOPE_ID != 'nationwide' or not settings.TRAINING_DEPARTMENTS_FILE:
            raise ValueError('月报和年报需要全国培训部门配置')
        end = shift((now or datetime.now(TZ)).astimezone(TZ), 0)
        start = shift(end, -1)
        period_key, period_label = start.strftime('%Y-%m'), f'{start.year} 年 {start.month} 月'
    else:
        start, end = window(now)
        year, week, _ = start.isocalendar()
        period_key, period_label = f'{year}-W{week:02}', f'{year} 第 {week} 周'
    lock = LeaderLock(f'training:report:{task.task_id}:{period_key}', ttl=3600)
    if not lock.try_acquire():
        return None
    run = None
    begun = time.monotonic()
    existing = None
    try:
        revision = training_revision()
        existing = await mongodb_manager.db[repo.RUNS_COLLECTION].find_one({
            'task_id': task.task_id, 'period_key': period_key, 'status': {'$in': [RunStatus.SUCCESS.value, RunStatus.FAILED.value]} if refresh_existing or refresh_if_changed else RunStatus.SUCCESS.value}, sort=[('triggered_at', -1)])
        if existing and not refresh_existing and (not refresh_if_changed or
                (existing['status'] == RunStatus.SUCCESS.value and existing.get('training_revision') == revision)):
            return existing['run_id']
        if existing:
            rid, thread = existing['run_id'], existing['thread_id']
            run = await repo.get_run(rid)
        else:
            rid = uuid.uuid4().hex
            thread = f'rz-agent-sched-{task.task_id}-{rid}'
            run = await repo.create_run(task.task_id, run_id=rid, thread_id=thread,
                                        preset_key=task.template_id, period_key=period_key, period_label=period_label)
        if not existing or existing['status'] != RunStatus.SUCCESS.value:
            await repo.finish_run(rid, status=RunStatus.RUNNING)
        if monthly or yearly:
            if yearly:
                from service.query.training.yearly import collect_year
                from service.query.training.yearly_render import render_year as render
                data = snapshot or await collect_year(settings.TRAINING_DEPARTMENTS_FILE, start, end)
                if data.get('start') != start.isoformat() or data.get('end_exclusive') != end.isoformat():
                    raise ValueError('年报统计期间不符')
                c = data['coverage']['全国']
            else:
                from service.query.training.monthly import collect_month
                from service.query.training.monthly_render import render_month as render
                data = snapshot or await collect_month(settings.TRAINING_DEPARTMENTS_FILE, end, cache_dir)
                if data['month'] != period_key:
                    raise ValueError('月报统计期间不符')
                c = data['stats'][period_key]['全国']
            if data.get('scope') != 'nationwide' or data.get('plan_method') != 'plan_id':
                raise ValueError('报告范围或计划关联方式不符')
            folder = Path(settings.AGENT_ANALYSIS_DATA_DIR) / thread / 'training'
            folder.mkdir(parents=True, exist_ok=True)
            filename = f'training-report-{period_key}.pdf'
            temporary_review = folder / 'training-review.json.tmp'
            navigation = await asyncio.to_thread(render, data, folder / (filename + '.tmp'), settings.RZ_CJK_FONT,
                                                  review_target=temporary_review)
            artifacts = publish_training_files(folder, filename, data, temporary_review)
            prefix = f'/api/v1/chat/agent/artifacts/{thread}/training/'
            text = (f"{period_label}全国共开展 {c.get('first',0)+c.get('retry',0)} 项培训，"
                    f"覆盖 {c['people']} 人，应参训 {c.get('all',0)} 人次。")
            if yearly:
                text += f'统计截至 {(end-timedelta(days=1)).date()}。'
            else:
                text += f"月末遗留 {c.get('pending',0)} 项。"
            await repo.finish_run(rid, status=RunStatus.SUCCESS, final_reply=text,
                                  artifact_urls=[prefix + item for item in artifacts],
                                  report_navigation=navigation,
                                  duration_ms=int((time.monotonic() - begun) * 1000))
            return rid
        park = bool(settings.TRAINING_DEPARTMENTS_FILE)
        if park:
            from service.query.training.park import collect_park
            snapshot = snapshot or await collect_park(settings.TRAINING_DEPARTMENTS_FILE, start, end, scope_id=settings.TRAINING_SCOPE_ID, include_previous=True)
        else:
            plans = await list_plans(settings.TRAINING_CATEGORY_ID)
            snapshot = snapshot or await collect(settings.TRAINING_CATEGORY_ID, start, end, plans=plans)
        snapshot = reporting_week(snapshot)
        if (snapshot['start'] != start.isoformat() or snapshot['end_exclusive'] != end.isoformat()
                or snapshot['category_id'] != (settings.TRAINING_SCOPE_ID if park else settings.TRAINING_CATEGORY_ID)):
            raise ValueError('Snapshot does not match report scope and period')
        folder = Path(settings.AGENT_ANALYSIS_DATA_DIR) / thread / 'training'
        folder.mkdir(parents=True, exist_ok=True)
        filename = f'training-report-{start.date()}_{(end - timedelta(days=1)).date()}.pdf'
        from service.query.training.analysis import analyze
        from service.query.training.retake_history import collect_history
        if not park:
            snapshot['retake_history'] = await collect_history(snapshot, plans)
        from service.query.training.personnel import resolve_weekly
        await resolve_weekly(snapshot)
        snapshot['analysis'] = analyze(snapshot)
        from service.query.training.plan_timing import fetch_plans, conclusion
        if not park:
            from service.query.training.plan_links import load_links, plan_years, reconcile
            cid = settings.TRAINING_CATEGORY_ID
            snapshot['annual_plan'] = await fetch_plans(cid, plan_years(start, end))
            evidence = {r['activity']['id']:r for r in snapshot['activities'] + snapshot['excluded_activities']}
            scopes = [dict(name=settings.TRAINING_SCOPE_LABEL, category_id=cid,
                           annual=snapshot['annual_plan'], ids=list(evidence))]
            await load_links(scopes, {p['id']:p for p in plans}, evidence, start, end)
            snapshot['publication_timing'] = reconcile(scopes, evidence, start, end)
            from service.query.training.comparison import previous_week
            snapshot['previous_week'] = await previous_week(snapshot, [{'scope': {'category_id':settings.TRAINING_CATEGORY_ID}, 'plans':plans}])
        if snapshot['publication_timing'].get('method') != 'plan_id':
            raise ValueError('旧周报快照缺少原生计划关联，请重新采集')
        from service.query.training.plan_timing import report_timing
        snapshot['publication_timing'] = report_timing(snapshot, snapshot['publication_timing'])
        if not park:
            from service.query.training.summary import published_count
            snapshot['published_count'] = await published_count(plans,start,end,[*snapshot['activities'],*snapshot.get('excluded_activities',[])])
        snapshot['report_version'] = 'training-analysis-v15'
        from service.query.training.analysis_render import render_pdf
        temporary_review = folder / 'training-review.json.tmp'
        navigation = await asyncio.to_thread(render_pdf, snapshot, folder / (filename + '.tmp'),
                                             settings.RZ_CJK_FONT, settings.TRAINING_SCOPE_LABEL,
                                             review_target=temporary_review)
        artifacts = publish_training_files(folder, filename, snapshot, temporary_review)
        prefix = f'/api/v1/chat/agent/artifacts/{thread}/training/'
        overview = snapshot['analysis']['overview']
        due = next(x for x in snapshot['analysis']['by_phase'] if x['phase'] == '已到期')
        pass_rate = f"{due['pass_rate']:.2%}" if due['pass_rate'] is not None else '暂无数据'
        text = (f"- 上周开始培训 {overview['activities']} 场，其中 {due['activities']} 场已到期，到期合格率 {pass_rate}。\n"
                f"统计区间 {start.date()} 至 {end.date()}（不含）；完成状态为取数时快照。\n"
                f"{conclusion(snapshot['publication_timing'])}")
        await repo.finish_run(rid, status=RunStatus.SUCCESS, final_reply=text,
                             artifact_urls=[prefix + item for item in artifacts],
                             report_navigation=navigation,
                             duration_ms=int((time.monotonic() - begun) * 1000))
        await mongodb_manager.db[repo.RUNS_COLLECTION].update_one(
            {'run_id': rid}, {'$set': {'training_revision': revision}})
        return rid
    except Exception as e:
        if existing and existing['status'] == RunStatus.SUCCESS.value:
            await mongodb_manager.db[repo.RUNS_COLLECTION].update_one(
                {'run_id': existing['run_id']}, {'$set': {k: v for k, v in existing.items() if k != '_id'}})
        elif run:
            # Client errors are sanitized; do not dump request bodies or credentials.
            await repo.finish_run(run.run_id, status=RunStatus.FAILED,
                                 error=f'{type(e).__name__}: {str(e)[:300]}',
                                 duration_ms=int((time.monotonic() - begun) * 1000))
        raise
    finally:
        lock.release()
