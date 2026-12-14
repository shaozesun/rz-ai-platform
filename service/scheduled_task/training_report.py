"""One shared training analysis per previous natural week, using confirmed business rules."""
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
from service.query.training.summary import collect, list_plans, reporting_week, window, facts

KEY = 'training__langfang_ops__weekly'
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
                             settings.TRAINING_SCOPE_LABEL], ensure_ascii=False).encode())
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


async def ensure_task():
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
        await repo.enable_system_tasks({KEY: CRON})
        await repo.disable_duplicate_system_tasks([KEY])
        return await repo.get_task(task.task_id)
    finally:
        lock.release()


async def run_training_task(task, *, now: datetime | None = None, snapshot: dict | None = None,
                            refresh_existing: bool = False, refresh_if_changed: bool = False):
    if task.template_id != KEY:
        raise ValueError('Unsupported training report scope')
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
                                        preset_key=KEY, period_key=period_key, period_label=period_label)
        if not existing or existing['status'] != RunStatus.SUCCESS.value:
            await repo.finish_run(rid, status=RunStatus.RUNNING)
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
        source = folder / 'training-source.json'
        filename = f'training-report-{start.date()}_{(end - timedelta(days=1)).date()}.pdf'
        from service.query.training.analysis import analyze
        from service.query.training.retake_history import collect_history
        if not park:
            snapshot['retake_history'] = await collect_history(snapshot, plans)
        snapshot['analysis'] = analyze(snapshot)
        from service.query.training.plan_timing import fetch_plans, audit, conclusion
        from service.query.training.client import TrainingError
        if not park:
            try:
                years = {start.year, (end - timedelta(seconds=1)).year}
                snapshot['annual_plan'] = await fetch_plans(settings.TRAINING_CATEGORY_ID, years)
            except TrainingError as e:
                snapshot['annual_plan'] = {'items': [], 'error': str(e)}
            snapshot['publication_timing'] = audit(snapshot, snapshot['annual_plan'])
        if not park:
            from service.query.training.comparison import previous_week
            snapshot['previous_week'] = await previous_week(snapshot, [{'scope': {'category_id':settings.TRAINING_CATEGORY_ID}, 'plans':plans}])
        from service.query.training.plan_timing import report_timing
        snapshot['publication_timing'] = report_timing(snapshot, snapshot['publication_timing'])
        if not park:
            from service.query.training.summary import published_count
            snapshot['published_count'] = await published_count(plans,start,end,[*snapshot['activities'],*snapshot.get('excluded_activities',[])])
        snapshot['report_version'] = 'training-analysis-v14'
        from service.query.training.analysis_render import render_pdf
        temporary_pdf = folder / (filename + '.tmp')
        navigation = await asyncio.to_thread(render_pdf, snapshot, temporary_pdf, settings.RZ_CJK_FONT, settings.TRAINING_SCOPE_LABEL)
        temporary_source = source.with_suffix('.json.tmp')
        temporary_source.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary_source.chmod(0o600)
        temporary_source.replace(source)
        temporary_pdf.replace(folder / filename)
        prefix = f'/api/v1/chat/agent/artifacts/{thread}/training/'
        f = facts(snapshot)
        overview = snapshot['analysis']['overview']
        pass_rate = f"{overview['pass_rate']:.2%}" if overview['pass_rate'] is not None else '无分母'
        text = (f"- 上周培训活动 {f['activities']} 项，应参训 {overview['total']} 人次，培训考试合格率 {pass_rate}。\n"
                f"统计区间 {start.date()} 至 {end.date()}（不含）；完成状态为取数时快照。\n"
                f"{conclusion(snapshot['publication_timing'])}")
        await repo.finish_run(rid, status=RunStatus.SUCCESS, final_reply=text,
                             artifact_urls=[prefix + filename, prefix + source.name],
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
