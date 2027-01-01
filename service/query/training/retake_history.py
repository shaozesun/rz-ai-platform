"""Trace last week's retakes to earlier attempts without changing weekly totals."""
from datetime import datetime
import re

from .analysis import topic
from .client import get
from .summary import TZ, course_set, collect_details, started_at, exclude_invalid, release_label, reporting_week


async def collect_history(snapshot, plans, *, request=get):
    seeds = {}
    # Use exactly the report cohort; a future-ending retake cannot seed this issue.
    for row in reporting_week(snapshot)['activities']:
        p = row['activity']
        if release_label(p) == '补考':
            seeds[p['id']] = p
    groups = {}
    for p in seeds.values():
        if not p.get('onboarding'):
            groups.setdefault(topic(p['name']), []).append(p)
    needed, selection = {}, []
    for name, retakes in sorted(groups.items()):
        cutoff = max(started_at(p) for p in retakes)
        # Preserve original department/year/week in topic; never fuzzy-match recurring trainings.
        candidates = [p for p in plans if not p.get('onboarding') and topic(p['name']) == name and started_at(p) <= cutoff]
        candidates = {p['id']: p for p in candidates}
        candidates.update({p['id']: p for p in retakes})
        ordered = sorted(candidates.values(), key=lambda p: (p['startTime'], p['id']))
        needed.update({p['id']: p for p in ordered})
        selection.append((name, ordered, {p['id'] for p in retakes}))
    onboarding = [p for p in seeds.values() if p.get('onboarding')]
    if onboarding:
        cutoff = max(started_at(p) for p in onboarding)
        needed.update({p['id']:p for p in plans if p.get('onboarding') and started_at(p)<=cutoff})
    records = await collect_details(list(needed.values()), request=request)
    filtered = exclude_invalid({'activities': records})
    records = {r['activity']['id']: r for r in filtered['activities']}
    # Batches may share courses but have disjoint rosters. Trace each person independently.
    histories = {}
    for row in records.values():
        p = row['activity']
        courses = course_set(row)
        if not p.get('onboarding') or not courses:
            continue
        for user in row['users']:
            histories.setdefault((user['userId'], courses), []).append(p)
    selection = [(*item, None) for item in selection]
    for (uid, courses), attempts in histories.items():
        current = {p['id'] for p in attempts if p['id'] in seeds}
        if current:
            attempts.sort(key=lambda p:(p['startTime'],p['id']))
            selection.append((attempts[0]['name'], attempts, current, uid))
    output = []
    for name, ordered, seed_ids, uid in selection:
        ordered = [p for p in ordered if p['id'] in records]
        if not any(p['id'] in seed_ids for p in ordered):
            continue
        first = [p for p in ordered if release_label(p) == '首考']
        status = ('已匹配首考及历次补考' if len(first) == 1 else
                  '未找到同名首考，关联待确认' if not first else '存在多个同名首考，关联待确认')
        if len(first) == 1 and any(started_at(p) < started_at(first[0]) for p in ordered if p['id'] in seed_ids):
            status = '补考开始时间早于同名首考，关联待确认'
        elif len(first) == 1:
            # Earlier retakes cannot belong to a later first attempt.
            ordered = [p for p in ordered if started_at(p) >= started_at(first[0])]
        attempts = []
        for p in ordered:
            users = records[p['id']]['users']
            if uid is not None:
                users = [u for u in users if u['userId']==uid]
            pending = [{k: u.get(k) for k in ('userId', 'name', 'deptName')}
                       for u in users if u.get('isCompletion') is False]
            unknown = [{k: u.get(k) for k in ('userId', 'name', 'deptName')}
                       for u in users if u.get('isCompletion') is not True and u.get('isCompletion') is not False]
            attempts.append(dict(activity_id=p['id'], name=p['name'], type=release_label(p),
                                 created=p['createdAt'], start=p.get('startTime'), end=p.get('endTime'),
                                 creator=p.get('createUserName') or '未提供', in_report_week=p['id'] in seed_ids,
                                 total=len(users), passed=sum(u.get('isCompletion') is True for u in users),
                                 pending=pending, unknown=unknown))
        output.append(dict(topic=name, relation=status, attempts=attempts, onboarding_uid=uid))
    used = {a['activity_id'] for group in output for a in group['attempts']}
    return dict(snapshot_at=datetime.now(TZ).isoformat(), groups=output,
                records=[r for k,r in records.items() if k in used], excluded_activities=filtered['excluded_activities'],
                rule='以报告周内开始的补考为入口，保留原培训部门年份周次，追溯同名记录。廊坊综合部入职培训按人员和课程 ID 组合追溯')


def tracking_table(history):
    """One row per training and participant department; keep each retake round separate."""
    records = {r['activity']['id']: r for r in history.get('records', [])}
    output, rounds = [], set()

    def users(attempt, dept):
        return [u for u in records.get(attempt['activity_id'], {}).get('users', [])
                if (u.get('deptName') or '部门未提供') == dept]

    def names(people):
        return '、'.join(u.get('name') or '姓名未提供' for u in people) or '—'

    def pending_names(people, *, exclude_unwatched=False, original_users=None):
        result = []
        for u in people:
            if u.get('isCompletion') is True:
                continue
            if u.get('isCompletion') is False:
                if exclude_unwatched and unwatched(u):
                    continue
                name = u.get('name') or '姓名未提供'
                if original_users is not None:
                    original = original_users.get(u['userId'])
                    if original is None:
                        name += '（首考无此人员，待核）'
                    elif original.get('isCompletion') is True:
                        name += '（首考当前已完成，待核）'
                result.append(name)
            else:
                result.append((u.get('name') or '姓名未提供') + '（状态待核对）')
        return '、'.join(result) or '—'

    def unwatched(u):
        return (u.get('isCompletion') is False and not u.get('firstStudyTime')
                and u.get('studyTime') == 0 and u.get('studyNum') == 0)

    for group in history.get('groups', []):
        attempts = group['attempts']
        originals = [a for a in attempts if a['type'] == '首考']
        retakes = [a for a in attempts if a['type'] == '补考']
        numbered = {}
        for index, a in enumerate(retakes, 1):
            match = re.search(r'(?:重考|补考)\s*(\d+)', a['name'])
            number = int(match[1]) if match and int(match[1]) > 0 else index
            numbered.setdefault(number, []).append(a)
            rounds.add(number)
        all_users = [u for a in attempts for u in records.get(a['activity_id'], {}).get('users', [])]
        departments = sorted({u.get('deptName') or '部门未提供' for u in all_users
                              if u.get('isCompletion') is not True})
        if not departments:
            # Keep fully completed histories once, without repeating empty rows for every class.
            departments = ['全部参训部门']
        for original in originals or [None]:
            original_users = ({u['userId']: u for u in records.get(original['activity_id'], {}).get('users', [])}
                              if original else None)
            for dept in departments:
                first_users = users(original, dept) if original else []
                row = dict(department=dept, training=original['name'] if original else group['topic'],
                           creator=original['creator'] if original else '首考待确认',
                           start=original['start'] if original else '待确认', end=original['end'] if original else '待确认',
                           unwatched=names([u for u in first_users if unwatched(u)]) if original else '待确认',
                           unqualified=pending_names(first_users, exclude_unwatched=True) if original else '待确认',
                           retakes={})
                if group['relation'] != '已匹配首考及历次补考':
                    row['training'] += '（关联待确认）'
                for number, items in numbered.items():
                    row['retakes'][number] = dict(
                        unqualified='\n'.join(pending_names(users(a, dept), original_users=original_users) for a in items),
                        start='\n'.join(a['start'] or '未提供' for a in items),
                        end='\n'.join(a['end'] or '未提供' for a in items))
                output.append(row)
    return {'rounds': sorted(rounds), 'rows': output}


def unresolved_history(history):
    """Keep any participant with two consecutive incomplete attempts at this issue's retake."""
    from copy import deepcopy
    result = deepcopy(history)
    records = {r['activity']['id']: r for r in result.get('records', [])}
    as_of = datetime.fromisoformat(history['snapshot_at']) if history.get('snapshot_at') else datetime.now(TZ)
    def expired(a):
        try:
            return datetime.strptime(a['end'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ) <= as_of
        except (ValueError,TypeError,KeyError):
            return False
    selected = []
    kept_records = {}
    for group in result.get('groups', []):
        if group['relation'] != '已匹配首考及历次补考':
            continue
        attempts = group['attempts']
        endpoints = [i for i, a in enumerate(attempts) if a['type'] == '补考' and a['in_report_week'] and expired(a)]
        if not endpoints:
            continue
        chain = attempts[:max(endpoints)+1]
        if len(chain) < 2 or chain[0]['type'] != '首考' or not all(expired(a) for a in chain[-2:]):
            continue
        # Missing or duplicate numbered rounds cannot establish consecutive attempts.
        valid = True
        for index, a in enumerate(chain[1:], 1):
            match = re.search(r'(?:重考|补考)\s*(\d+)', a['name'])
            number = index + int(group.get('onboarding_uid') is not None)
            if a['type'] != '补考' or (match and int(match[1]) != number):
                valid = False
        if not valid:
            continue
        rosters = [{u['userId']: u for u in records.get(a['activity_id'], {}).get('users', [])} for a in chain]
        eligible = {uid for uid in rosters[-1]
                    if all(uid in roster and roster[uid].get('isCompletion') is False
                           for roster in rosters[-2:])}
        if group.get('onboarding_uid') is not None:
            eligible.intersection_update([group['onboarding_uid']])
        if not eligible:
            continue
        group['attempts'] = chain
        group['unresolved_user_ids'] = sorted(eligible)
        selected.append(group)
        for a in chain:
            row = deepcopy(records[a['activity_id']])
            keep = eligible.union(u['userId'] for u in kept_records.get(a['activity_id'], {}).get('users', []))
            row['users'] = [u for u in row['users'] if u['userId'] in keep]
            kept_records[a['activity_id']] = row
            a['pending'] = [u for u in a['pending'] if u['userId'] in eligible]
            a['unknown'] = [u for u in a['unknown'] if u['userId'] in eligible]
    result['groups'] = selected
    result['records'] = list(kept_records.values())
    return result


def compact_unresolved(history):
    selected = unresolved_history(history)
    records = {r['activity']['id']:r for r in selected['records']}
    result = []
    for group in selected['groups']:
        for uid in group['unresolved_user_ids']:
            failed = []
            person = None
            for attempt in reversed(group['attempts']):
                try:
                    deadline = datetime.strptime(attempt['end'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
                    as_of = datetime.fromisoformat(history['snapshot_at']) if history.get('snapshot_at') else datetime.now(TZ)
                    if deadline > as_of:
                        break
                except (KeyError, ValueError, TypeError):
                    break
                user = next((u for u in records[attempt['activity_id']]['users'] if u['userId']==uid), None)
                if user is None or user.get('isCompletion') is not False:
                    break
                person = person or user
                failed.append(attempt['name'])
            dept = person.get('personnel_department') or person.get('deptName') or '部门未提供'
            park = person.get('personnel_park')
            if park and not dept.startswith((park + '/', park + ' / ')):
                dept = park + ' / ' + dept
            result.append(dict(dept=dept,name=person.get('name') or '姓名未提供',
                               failures=len(failed),exams=list(reversed(failed))))
    return result
