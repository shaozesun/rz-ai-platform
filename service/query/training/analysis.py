"""Deterministic weekly training analysis under the user's confirmed business definitions."""
from collections import Counter, defaultdict
from datetime import datetime
import re

from .summary import TZ, reporting_week, release_label


def rate(passed, total):
    return passed / total if total else None


def timestamp(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
    except (TypeError, ValueError):
        return None


def phase(plan, as_of):
    start, end = timestamp(plan.get('startTime')), timestamp(plan.get('endTime'))
    if start is None or end is None or start > end:
        return '时间缺失或异常'
    if as_of < start:
        return '未开始'
    return '已到期' if as_of >= end else '进行中'


def topic(name):
    # Keep department, year and week; only remove the explicitly specified retake annotation.
    text = (name or '').replace('（', '(').replace('）', ')')
    text = re.sub(r'\(\s*(?:重考|补考)\s*\d*\s*\)', '', text)
    text = re.sub(r'(?:重考|补考)\s*\d*', '', text)
    return re.sub(r'\s+', '', text)


def bucket():
    return dict(activities=set(), people=set(), total=0, passed=0, pending=0, unknown=0, overdue=0)


def add(b, aid, user, is_overdue):
    b['activities'].add(aid)
    b['people'].add(user['userId'])
    b['total'] += 1
    done = user.get('isCompletion')
    if done is True:
        b['passed'] += 1
    elif done is False:
        b['pending'] += 1
        b['overdue'] += int(is_overdue)
    else:
        b['unknown'] += 1


def finish(b):
    return {**b, 'activities': len(b['activities']), 'people': len(b['people']),
            'pass_rate': rate(b['passed'], b['total'])}


def analyze(snapshot):
    snapshot = reporting_week(snapshot)
    as_of = datetime.fromisoformat(snapshot['snapshot_at'])
    if as_of.tzinfo is None:
        raise ValueError('Snapshot timestamp must include timezone')
    overview = bucket()
    by_type = {kind: bucket() for kind in ('首考', '补考')}
    by_phase = {kind: bucket() for kind in ('已到期', '进行中', '未开始', '时间缺失或异常')}
    departments, people = defaultdict(bucket), {}
    published, creators = Counter(), Counter()
    activities, pending, unknown = [], [], []
    for row in snapshot['activities']:
        p = row['activity']
        aid, kind, state = p['id'], release_label(p), phase(p, as_of)
        local = bucket()
        for b in (overview, by_type[kind], by_phase[state]):
            b['activities'].add(aid)
        published[p['createdAt'][:10]] += 1
        creators[(p.get('createUserId', ''), p.get('createUserName') or '未提供')] += 1
        for user in row['users']:
            dept = user.get('personnel_department') or user.get('deptName') or '部门未提供'
            park = user.get('personnel_park')
            if park and not dept.startswith((park + '/', park + ' / ')):
                dept = park + ' / ' + dept
            for b in (overview, local, by_type[kind], by_phase[state], departments[dept]):
                add(b, aid, user, state == '已到期')
            entry = {'activity_id': aid, 'activity': p['name'], 'type': kind, 'phase': state,
                     'start': p.get('startTime'), 'end': p.get('endTime'), 'creator': p.get('createUserName') or '未提供',
                     'user_id': user['userId'], 'name': user.get('name') or '姓名未提供', 'dept': dept}
            done = user.get('isCompletion')
            if done is False:
                seen = bool(user.get('firstStudyTime')) or any(
                    isinstance(user.get(k), (int, float)) and user[k] > 0 for k in ('studyTime', 'studyNum'))
                absent = (not user.get('firstStudyTime') and user.get('studyTime') == 0 and user.get('studyNum') == 0)
                entry['watch_status'] = '已观看' if seen else '未观看' if absent else '观看状态待核对'
                pending.append(entry)
                person = people.setdefault(user['userId'], {'user_id': user['userId'], 'name': entry['name'],
                                                          'departments': set(), 'items': [], 'overdue': 0})
                person['departments'].add(dept)
                person['items'].append(entry)
                person['overdue'] += int(state == '已到期')
            elif done is not True:
                unknown.append(entry)
        local['activities'].add(aid)
        activity = {**finish(local), 'id': aid, 'name': p['name'], 'type': kind, 'phase': state,
                    'created': p['createdAt'], 'creator': p.get('createUserName') or '未提供',
                    'start': p.get('startTime'), 'end': p.get('endTime')}
        activity['all_passed'] = activity['total'] > 0 and activity['passed'] == activity['total']
        activities.append(activity)
    pending.sort(key=lambda x: (x['phase'] != '已到期', x['end'] or '', x['activity'], x['user_id']))
    followup = [{**p, 'departments': sorted(p['departments']), 'pending': len(p['items'])} for p in people.values()]
    followup.sort(key=lambda p: (-p['overdue'], -p['pending'], p['user_id']))
    overview = finish(overview)
    exception_groups = {}
    for item in pending:
        if item['phase'] != '已到期':
            continue
        key = (item['dept'], item['activity_id'])
        group = exception_groups.setdefault(key, {k: item[k] for k in ('dept', 'activity', 'creator', 'start', 'end')})
        group.setdefault('unwatched', {})
        group.setdefault('unqualified', {})
        if item['watch_status'] == '未观看':
            group['unwatched'][item['user_id']] = item['name']
        else:
            name = item['name'] + ('（观看状态待核对）' if item['watch_status'] == '观看状态待核对' else '')
            group['unqualified'][item['user_id']] = name
    exceptions = [{**g, 'unwatched': list(g['unwatched'].values()), 'unqualified': list(g['unqualified'].values())}
                  for g in exception_groups.values()]
    return {'overview': {**overview, 'all_passed_activities': sum(a['all_passed'] for a in activities),
                         'pending_people': len(followup), 'overdue_pending_people': sum(p['overdue'] > 0 for p in followup),
                         'unwatched': sum(p['watch_status'] == '未观看' for p in pending)},
            'by_type': [{'type': k, **finish(v)} for k, v in by_type.items()],
            'by_phase': [{'phase': k, **finish(v)} for k, v in by_phase.items()],
            'departments': sorted([{'dept': k, **finish(v)} for k, v in departments.items()], key=lambda x: (-x['total'], x['dept'])),
            'published': sorted(published.items()),
            'creators': [{'id': k[0], 'name': k[1], 'activities': n} for k, n in creators.most_common()],
            'activities': activities, 'pending': pending, 'unknown': unknown, 'followup': followup,
            'exception_rows': exceptions,
            'retake_history': snapshot.get('retake_history'),
            'definitions': {'type': '普通培训按重考或补考标记区分，廊坊综合部入职培训按线上轮次区分',
                            'pass': '业务确认培训合格等于考试合格，按人员 isCompletion=true 统计合格人次',
                            'denominator': '应参训名单人次；非实际已参加考试人数，未合格包括待考/未通过，现有字段无法区分',
                            'snapshot': '合格状态为取数时快照，不代表历史截止时状态或首次考试一次通过率'}}
