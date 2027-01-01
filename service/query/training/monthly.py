"""Natural-month training cohorts. Keep attendance, plan slots and repeat issues separate."""
import asyncio
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

from .analysis import timestamp, topic
from .client import TrainingError, get
from .personnel import load_directory, learner_affiliation
from .plan_timing import fetch_plans, monday, normalized, single_course_id
from .plan_links import load_links, plan_years, reconcile
from .summary import TZ, course_set, collect_details, list_plans, release_label, started_at


def shift(day, n):
    year, m = divmod(day.year * 12 + day.month - 1 + n, 12)
    return day.replace(year=year, month=m + 1, day=1, hour=0, minute=0, second=0, microsecond=0)


async def request(path, params):
    for attempt in range(4):
        try:
            return await get(path, params)
        except TrainingError as exc:
            if '网络请求失败' not in str(exc) or attempt == 3:
                raise
            await asyncio.sleep(2 ** attempt)


async def collect_month(filename, end, cache=None):
    """Optional private cache is for a single historical backfill only."""
    start = shift(end, -6)
    departments = []
    plans, catalog = {}, {}
    for scope in json.loads(Path(filename).read_text()):
        cid = scope['category_id']
        for attempt in range(3):
            try:
                listed = await list_plans(cid, request=request)
                break
            except TrainingError as exc:
                if '分页' not in str(exc) or attempt == 2:
                    raise
                await asyncio.sleep(2)
        annual = await fetch_plans(cid, plan_years(shift(end,-1), end), request=request)
        dept = dict(name=scope['name'], park=scope['park'], category_id=cid, annual=annual, listed=listed, ids=[])
        departments.append(dept)
        for p in listed:
            catalog[p["id"]] = p
            if start <= started_at(p) < end and p['id'] not in plans:
                plans[p['id']] = p
                dept['ids'].append(p['id'])
    rows = {}
    missing = []
    for aid, p in plans.items():
        if cache and str(aid).isdigit() and (cache / aid).is_file():
            r = json.loads((cache / aid).read_text())
            if all(r['activity'].get(k) == p.get(k) for k in ('id','updatedAt','startTime','name')):
                rows[aid] = r
                continue
        missing.append(p)
    for i in range(0, len(missing), 30):
        for row in await collect_details(missing[i:i+30], request=request):
            rows[row['activity']['id']] = row
    await load_links(departments, catalog, rows, shift(end, -1), end, get)
    # Only the outstanding, repeat-failure and follow-up lists need learner locations.
    due = (row for row in rows.values() if (finish := timestamp(row['activity'].get('endTime'))) and finish < end)
    return build_month(end, departments, rows, directory=await load_directory(due, failures_only=True))


def counts():
    return Counter()


def update(c, users):
    c['n'] += len(users)
    for u in users:
        if u.get('isCompletion') is True:
            c['pass'] += 1
        elif u.get('isCompletion') is False:
            if not u.get('firstStudyTime') and u.get('studyTime') == u.get('studyNum') == 0:
                c['absent'] += 1
            else:
                c['other'] += 1
        else:
            c['unknown'] += 1


def follow_up(last, uid, attempts, end):
    """Check subsequent rosters through the Sunday after the last deadline."""
    cutoff = monday(last) + timedelta(days=14)
    eligible = [users for day, users in attempts if last.date() <= day < min(cutoff, end.date())]
    if any(uid in users for users in eligible):
        return '已安排'
    if cutoff > end.date():
        return '观察期未满'
    return '名单未见本人' if eligible else '未查到安排'


def retake_key(dept, row):
    plan = row['activity']
    # Onboarding batches with the same course set can have different names.
    courses = course_set(row)
    title = '新员工入职培训' if plan.get('onboarding') and courses else topic(plan['name'])
    return dept, title, courses


def build_month(end, departments, rows, *, directory=None):
    start = shift(end, -1)
    months = [shift(end, i).strftime('%Y-%m') for i in range(-6, 0)]
    current, prev = months[-1], months[-2]
    parks = sorted({d['park'] for d in departments})
    stats = {m: {p: counts() for p in parks + ['全国']} for m in months}
    people = defaultdict(set)
    subjects, matrix = defaultdict(counts), defaultdict(lambda:defaultdict(counts))
    timing = reconcile(departments, rows, start, end)
    detail = {i['activity_id']:i for i in timing['details']}
    events, low = [], []
    retakes = defaultdict(list)
    for d in departments:
        valid = [rows[k] for k in d['ids'] if rows[k]['users'] and not rows[k].get('no_learners')
                 and not rows[k].get('history_unavailable')]
        for r in valid:
            p = r['activity']
            when = started_at(p)
            m = when.strftime('%Y-%m')
            if m not in stats:
                continue
            park = d['park']
            first = release_label(p) == '首考'
            finish = timestamp(p.get('endTime'))
            if not first and (not p.get('createdAt') or p['createdAt'][:10] < end.date().isoformat()):
                retakes[retake_key(d['name'], r)].append((when.date(), str(p['id']), {u['userId'] for u in r['users']}))
            for area in (park, '全国'):
                c = stats[m][area]
                c['missing_end'] += int(finish is None)
                c['first' if first else 'retry'] += 1
                c['all'] += len(r['users'])
                people[m, area].update(u['userId'] for u in r['users'])
                if finish and finish < shift(when, 1):
                    update(c, r['users'])
                    c['fn' if first else 'rn'] += len(r['users'])
                    c['fp' if first else 'rp'] += sum(u.get('isCompletion') is True for u in r['users'])
                    if first:
                        c['fu'] += sum(u.get('isCompletion') is not True and u.get('isCompletion') is not False for u in r['users'])
                        c['fa'] += sum(u.get('isCompletion') is False and not u.get('firstStudyTime')
                                       and u.get('studyTime') == u.get('studyNum') == 0 for u in r['users'])
                else:
                    c['open'] += 1
            if not finish or finish >= end:
                continue
            events.append((finish, when, str(p['id']), d['name'], park, r, first))
            if m == current and first:
                item = detail[p['id']]
                group = subjects[item['discipline']]
                group['activities'] += 1
                update(group, r['users'])
                if item['project']:
                    update(matrix[normalized(item['project'])][park], r['users'])
                c = counts()
                update(c, r['users'])
                if c['n'] >= 10 and c['pass'] < c['n']:
                    low.append(dict(dept=d['name'], name=p['name'], creator=item['creator'], **c))
    for m in months:
        for area, c in stats[m].items():
            c['people'] = len(people[m, area])
            c['final'] = c['fp']
    # A cycle starts at each new first exam. Never credit a later exam to another employee.
    cycles, streaks, issues, multi = {}, {}, {}, {}
    last_attempt = {}
    history = []
    outstanding = {}
    first_failures = []
    for finish, when, aid, dept, park, row, first in sorted(events):
        p = row['activity']
        m = when.strftime('%Y-%m')
        special = p.get('onboarding')
        cid = course_set(row) if special else single_course_id(row)
        for u in row['users']:
            uid, passed = u['userId'], u.get('isCompletion')
            site, department = learner_affiliation(u, directory)
            key = (park, dept, 'onboarding', uid, cid or aid) if special else (park, dept, topic(p['name']))
            if first and (key not in cycles or (not special and cycles[key][0] != aid)):
                cycles[key] = (aid, when, cid, {})
            origin, initial, course, participants = cycles.get(key, ('unknown', None, None, {}))
            if course and cid and cid != course:
                continue
            ident = (key, origin, uid)
            if first and m == current and passed is False:
                attempts = [(day, ids) for day, _, ids in retakes.get(retake_key(dept, row), ())]
                first_failures.append(dict(user_id=uid, name=u.get('name') or '未提供',
                    personnel_park=site, department=department, activity_id=aid,
                    training=p['name'], deadline=finish.date().isoformat(),
                    absent=not u.get('firstStudyTime') and u.get('studyTime') == u.get('studyNum') == 0,
                    follow_up=follow_up(finish, uid, attempts, end)))
            if m == current and passed is False:
                outstanding[ident] = dict(
                    user_id=uid, name=u.get('name') or '未提供', department=department,
                    park=park, personnel_park=site, training=p['name'], deadline=finish.date().isoformat(), activity_id=aid,
                    type=release_label(p), start=p['startTime'], end=p['endTime'],
                    first_this_month=first or outstanding.get(ident, {}).get('first_this_month', False),
                    result='未观看' if not u.get('firstStudyTime') and u.get('studyTime') == u.get('studyNum') == 0 else '考试未合格')
            elif passed is True and not first and (initial is None or initial <= when):
                outstanding.pop(ident, None)
            if first and m == current and finish < end:
                person = multi.setdefault(uid, dict(name=u.get('name'), personnel_park=site, department=department,
                                                     n=0, passed=0, absent=0, failed=set()))
                person['n'] += 1
                person['passed'] += int(passed is True)
                if passed is False:
                    person.update(personnel_park=site, department=department)
                    person['failed'].add(cid or topic(p['name']))
                    person['absent'] += int(not u.get('firstStudyTime') and u.get('studyTime') == u.get('studyNum') == 0)
            if first and passed is False and finish < shift(when, 1):
                participants[uid] = True
            if not first and passed is True and uid in participants and initial <= when and finish < shift(initial, 1):
                for a in (park, '全国'):
                    stats[initial.strftime('%Y-%m')][a]['final'] += 1
                del participants[uid]
            if passed is True:
                streaks.pop(ident, None)
                if ident in issues:
                    issues[ident]['closed'] = finish.isoformat()
                    history.append(issues.pop(ident))
                continue
            if passed is not False:
                streaks.pop(ident, None)
                continue
            streak = streaks.setdefault(ident, [])
            streak.append(finish)
            if len(streak) >= 2:
                last_attempt[ident] = (finish, when, aid, retake_key(dept, row))
                issues[ident] = dict(park=park, personnel_park=site,
                                     department=department, name=u.get('name'),
                                     course=p['name'] if special else key[-1], count=len(streak), first=streak[0].isoformat(),
                                     opened=streak[1].isoformat(), last=finish.isoformat(), closed=None,
                                     days=(end.date()-timedelta(days=1)-streak[1].date()).days)
    for ident, issue in issues.items():
        finish, when, aid, group = last_attempt[ident]
        subsequent = [(day, users) for day, other, users in retakes[group]
                      if other != aid and day >= when.date()]
        issue['follow_up'] = follow_up(finish, ident[-1], subsequent, end)
    history.extend(issues.values())
    for m in months:
        for issue in history:
            opened = issue['opened'][:7]
            closed = (issue['closed'] or '9999-12')[:7]
            for area in (issue['park'], '全国'):
                c = stats[m][area]
                c['carry'] += int(opened < m <= closed)
                c['new'] += int(opened == m)
                c['resolved'] += int(closed == m)
                c['pending'] += int(opened <= m < closed)
    repeats = [dict(v,failed=len(v['failed'])) for v in multi.values() if len(v['failed']) >= 3]
    # Same-week courses run elsewhere are only evidence if the rosters overlap.
    for slot in timing['slots']:
        if slot['starts'] or slot['status']!='未发布':
            continue
        own={u['userId'] for d in departments if d['name']==slot['department'] for k in d['ids']
             if monday(started_at(rows[k]['activity'])).isoformat()==slot['date']
             for u in rows[k]['users']}
        for other in timing['slots']:
            if (other['department']==slot['department'] or other['date']!=slot['date']
                    or other['park']!=slot['park'] or other['status']!='按期'
                    or normalized(other['project'])!=normalized(slot['project'])):
                continue
            attendees={u['userId'] for k in other['activity_ids'] if k in rows and k not in other['retake_ids']
                       for u in rows[k]['users']}
            if own & attendees:
                slot['status'] = '跨部门待核实'
                slot['overlap'] = [other['department'],len(own & attendees)]
                break
    roster = sorted(outstanding.values(), key=lambda v:(not v['first_this_month'],v['park'],v['department'],v['name'],v['deadline']))
    return dict(outstanding=roster, first_failures=first_failures, scope="nationwide", month=current, previous=prev, months=months, parks=parks, stats=stats, slots=timing["slots"],
                plan_method=timing["method"],
                captured=datetime.now(TZ).isoformat(), plans=list(detail.values()), issues=history,
                repeated=sorted(repeats,key=lambda x:-x['failed']), subjects=subjects, matrix=matrix,
                lowest=sorted(low,key=lambda x:x.get('pass',0)/x['n'])[:10])
