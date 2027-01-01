"""Complete, validated collection and factual summaries; no LLM or grading inference."""
from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .client import TrainingError, TrainingNoLearners, TrainingNoCourses, get

TZ = ZoneInfo('Asia/Shanghai')


def window(now: datetime | None = None):
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        raise ValueError('now must include a timezone')
    monday = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    monday -= timedelta(days=monday.weekday())
    return monday - timedelta(days=7), monday


def created_at(plan):
    try:
        return datetime.strptime(plan['createdAt'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
    except (KeyError, TypeError, ValueError):
        raise TrainingError('培训活动缺少有效 createdAt，无法保证按发布周完整筛选') from None


def started_at(plan):
    try:
        return datetime.strptime(plan['startTime'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
    except (KeyError, TypeError, ValueError):
        raise TrainingError('培训缺少开始时间，无法确认所属培训周') from None


ONBOARDING_CATEGORY = '2594311224548131838'
ONBOARDING_NOTE = '廊坊综合部新员工入职培训按线上轮次统计。普通补考及分批补考计入首考，补考 2 及以后计入补考。无法据此推算线下首考合格率。'


def course_set(row):
    return tuple(sorted({str(item['course']['id']) for page in row.get('statistics_pages', [])
                         for item in page.get('courseRecordList', []) if (item.get('course') or {}).get('id')}))


def release_label(name):
    if isinstance(name, dict):
        if name.get('onboarding'):
            match = re.search(r'(?:重考|补考)\s*(\d+)(?![\d.])', name['name'])
            return '补考' if match and int(match[1]) >= 2 else '首考'
        name = name.get('name')
    # Business rule confirmed by the user: 重考 in the activity name means a retake.
    return '补考' if any(word in (name or '') for word in ('重考', '补考')) else '首考'


def exclude_invalid(snapshot):
    """Exclude only explicit upstream no-learner replies; keep evidence outside all totals."""
    valid = []
    excluded = {r['activity']['id']: r for r in snapshot.get('excluded_activities', [])}
    for row in snapshot['activities']:
        if ((row.get('no_learners') is True and row.get('source_message') == '计划没有包含任何学员')
                or (row.get('history_unavailable') is True and row.get('source_message') == '计划没有包含任何课程')):
            excluded[row['activity']['id']] = row
        else:
            valid.append(row)
    return {**snapshot, 'activities': valid, 'excluded_activities': list(excluded.values()),
            'exclusion_rule': '接口明确返回没有学员或没有课程的空培训不纳入任何培训统计'}


def reporting_week(snapshot):
    """Include training exactly by its start time in the report's half-open week."""
    start, end = datetime.fromisoformat(snapshot['start']), datetime.fromisoformat(snapshot['end_exclusive'])
    rows = {r['activity']['id']:r for key in ('out_of_period_activities','activities') for r in snapshot.get(key,[])}
    snapshot = exclude_invalid({**snapshot, 'activities':list(rows.values())})
    rows = {r['activity']['id']:r for r in snapshot['activities']}
    included, outside = [], []
    for row in rows.values():
        (included if start <= started_at(row['activity']) < end else outside).append(row)
    return {**snapshot,'activities':included,'out_of_period_activities':outside,
            'selection_field':'startTime','period_rule':'仅以培训开始时间落入报告周筛选，区间左闭右开'}


async def list_plans(category: str, *, request=get):
    base = dict(categoryIds=category, size=100, isMyCreated='false', planStatus=0,
                name_keyword='', isRecursion='true',
                startTime='2000-01-01 00:00:00', endTime='2100-01-01 00:00:00')
    first = await request('/training/backend/v1/plan/index', dict(base, page=1))
    if not isinstance(first, dict) or not isinstance(first.get('total'), int):
        raise TrainingError('培训列表分页结构无效')
    total = first['total']
    if total == 0 and first.get('planVoList') == []:
        return []
    size = first.get('size')
    if total < 0 or not isinstance(size, int) or size <= 0:
        raise TrainingError('培训列表分页参数无效')
    plans = []
    for page in range(1, max(1, math.ceil(total / size)) + 1):
        data = first if page == 1 else await request('/training/backend/v1/plan/index', dict(base, page=page))
        if data.get('total') != total or data.get('page') != page or data.get('size') != size:
            raise TrainingError('取数期间培训列表分页发生变化，请重试')
        rows = data.get('planVoList')
        if not isinstance(rows, list):
            raise TrainingError('培训列表缺少活动数组')
        plans.extend(rows)
    if len(plans) != total or len({p['id'] for p in plans}) != total:
        raise TrainingError('培训列表条数不符或活动 ID 重复，不能发布不完整报告')
    return plans


async def collect_details(plans, *, request=get):
    gate = asyncio.Semaphore(3)

    async def details(plan):
        async with gate:
            path = f'/training/backend/v1/plan/{plan["id"]}/statistics'
            params = dict(size=100, filed=0, completion=0, courseFiled=0)
            try:
                first = await request(path, dict(params, page=1))
            except TrainingNoCourses:
                return {'activity': plan, 'statistics_pages': [], 'users': [], 'no_learners': False,
                        'history_unavailable': True, 'source_message': '计划没有包含任何课程'}
            except TrainingNoLearners:
                return {'activity': plan, 'statistics_pages': [], 'users': [],
                        'no_learners': True, 'source_message': '计划没有包含任何学员'}
            count = first.get('userStatisticsCount')
            if not isinstance(count, int) or count < 0 or str(first.get('plan', {}).get('id')) != plan['id']:
                raise TrainingError('培训人员总数或活动关联无效')
            users = list(first.get('userStatisticsList', []))
            pages = [first]
            if count and not users:
                raise TrainingError('人员列表为空但总数非零')
            # Statistics does not echo size/page; derive actual page capacity, not assume it honored 100.
            capacity = len(users) or 100
            for page in range(2, math.ceil(count / capacity) + 1):
                data = await request(path, dict(params, page=page))
                if data.get('userStatisticsCount') != count or str(data.get('plan', {}).get('id')) != plan['id']:
                    raise TrainingError('取数期间培训人员范围发生变化，请重试')
                pages.append(data)
                users.extend(data.get('userStatisticsList', []))
            if len(users) != count or len({u['userId'] for u in users}) != count:
                raise TrainingError('培训人员分页条数不符或重复，不能发布不完整报告')
            return {'activity': plan, 'statistics_pages': pages, 'users': users, 'no_learners': False}

    return await asyncio.gather(*(details(p) for p in plans))


async def collect(category: str, start: datetime, end: datetime, *, request=get, plans=None):
    plans = await list_plans(category, request=request) if plans is None else plans
    selected = sorted([p for p in plans if start <= started_at(p) < end],
                      key=lambda p: (p['startTime'], p['id']))
    records = await collect_details(selected, request=request)
    return reporting_week({'category_id': category, 'start': start.isoformat(), 'end_exclusive': end.isoformat(),
            'snapshot_at': datetime.now(TZ).isoformat(), 'selection_field': 'startTime',
            'scan_time_range': ['2000-01-01 00:00:00', '2100-01-01 00:00:00'], 'scanned_activities': len(plans),
            'activities': records})


def facts(snapshot):
    snapshot = reporting_week(snapshot)
    users = [u for row in snapshot['activities'] for u in row['users']]
    return {'activities': len(snapshot['activities']), 'person_records': len(users),
            'people': len({u['userId'] for u in users}),
            'learning_complete': sum(u.get('isCompletion') is True for u in users),
            'learning_incomplete': sum(u.get('isCompletion') is False for u in users),
            'learning_unknown': sum(u.get('isCompletion') is not True and u.get('isCompletion') is not False for u in users),
            'no_learners': sum(row['no_learners'] for row in snapshot['activities'])}


async def published_count(plans, start, end, known=(), *, request=get):
    """Count creation-week publications, excluding explicit empty trainings."""
    indexed = {r['activity']['id']:r for r in known}
    selected = {p['id']:p for p in plans if start <= created_at(p) < end}
    gate = asyncio.Semaphore(3)
    async def valid(p):
        row = indexed.get(p['id'])
        if row:
            return not row.get('no_learners') and not row.get('history_unavailable')
        async with gate:
            try:
                await request(f'/training/backend/v1/plan/{p["id"]}/statistics',dict(page=1,size=1,filed=0,completion=0,courseFiled=0))
                return True
            except (TrainingNoLearners, TrainingNoCourses):
                return False
    return sum(await asyncio.gather(*(valid(p) for p in selected.values())))
