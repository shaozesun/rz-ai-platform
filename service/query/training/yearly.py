"""National calendar-year training cohorts, with bounded, auditable exam histories."""
import asyncio
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, date
from pathlib import Path

from .analysis import timestamp, topic
from .monthly import request, retake_key
from .personnel import load_directory, learner_affiliation
from .plan_links import load_links, reconcile, schedules
from .plan_timing import fetch_plans, monday
from .summary import TZ, list_plans, collect_details, release_label, started_at, course_set
from .client import TrainingError


def year_window(now, preview=False):
    local = now.astimezone(TZ)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = today if preview else today.replace(month=1, day=1)
    start = end.replace(year=end.year if preview else end.year-1, month=1, day=1)
    if start >= end:
        raise ValueError('今年尚无完整统计日')
    return start, end


def select_plans(plans, start, end):
    valid = [p for p in plans if start.year-1 <= started_at(p).year and started_at(p) < end
             and (not p.get('createdAt') or p['createdAt'] < end.strftime('%Y-%m-%d %H:%M:%S'))]
    # Only bring in prior-year topic chains that could contain an unresolved
    # issue or an exam followed by a retake in the reporting year.
    prior = Counter(topic(p['name']) for p in valid if started_at(p) < start and p.get('completionRatio') != 100)
    continued = {topic(p['name']) for p in valid if started_at(p) >= start and release_label(p) == '补考'}
    return [p for p in valid if started_at(p) >= start or prior[topic(p['name'])] >= 2
            or (prior[topic(p['name'])] and topic(p['name']) in continued)]


async def collect_year(filename, start, end):
    departments, plans = [], {}
    for scope in json.loads(Path(filename).read_text()):
        for attempt in range(3):
            try:
                listed = await list_plans(scope['category_id'], request=request)
                break
            except TrainingError as exc:
                if '分页' not in str(exc) or attempt == 2:
                    raise
                await asyncio.sleep(2)
        annual = await fetch_plans(scope['category_id'], [start.year], request=request)
        selected = select_plans(listed, start, end)
        ids = [p['id'] for p in selected if p['id'] not in plans]
        plans.update({p['id']:p for p in selected})
        departments.append(dict(name=scope['name'], park=scope['park'], category_id=scope['category_id'],
                                annual=annual, listed=selected, ids=ids))
    rows = {}
    batch = list(plans.values())
    for i in range(0,len(batch),40):
        for row in await collect_details(batch[i:i+40], request=request):
            rows[row['activity']['id']] = row
    await load_links(departments, plans, rows, start, end, request)
    directory = await load_directory(row for row in rows.values()
                                     if (finish := timestamp(row['activity'].get('endTime')))
                                     and started_at(row['activity']) <= finish < end)
    return await asyncio.to_thread(build_year, start, end, departments, rows, directory=directory)


def absent(user):
    return not user.get('firstStudyTime') and user.get('studyTime') == user.get('studyNum') == 0


def add_attempt(c, user):
    c['n'] += 1
    result = user.get('isCompletion')
    if result is True:
        c['pass'] += 1
    elif result is False:
        c['fail'] += 1
        c['absent' if absent(user) else 'other'] += 1
    else:
        c['unknown'] += 1


def plan_summary(departments, rows, start, end):
    # The first plan week can start in December of the previous calendar year.
    from .plan_timing import label
    audit = [dict(d,ids=[i for i in d['ids'] if started_at(rows[i]['activity']) >= start]) for d in departments]
    timing = reconcile(audit, rows, start-timedelta(days=start.weekday()), end)
    projects = {r['id']:r for d in departments for r in d['annual']['items']}
    counts, deviations = defaultdict(Counter), Counter()
    matrix = defaultdict(lambda:defaultdict(Counter))
    for item in timing['details']:
        cats = {projects[k].get('bigCategory') or '未分类' for k in item['plan_ids']}
        item['category'] = next(iter(cats)) if len(cats)==1 else '待归类'
        if item['direction'] in ('提前','延迟'):
            def week(key):
                return datetime.strptime(key+'-1','%G-W%V-%u').date()
            days = (week(item['published_week'])-week(item['planned_weeks'][0])).days
            item['gap'] = days//7
            deviations[str(max(-2,min(3,item['gap'])))] += 1
    for slot in timing['slots']:
        day = date.fromisoformat(slot['date'])
        slot['week'] = label(day)
        status = slot['status']
        if day+timedelta(days=7) > end.date() and not slot['starts']:
            status = slot['status'] = '计划周未结束'
        month = max(start.date(),day).month
        for c in (counts[slot['park']],counts['全国'],matrix[slot['park']][month]):
            c[status] += 1
            c['n'] += 1
            c['due'] += int(status!='计划周未结束')
    return dict(counts=counts, matrix=matrix, deviations=deviations, **timing)


def build_year(start, end, departments, rows, *, directory=None):
    if start.month != 1 or start.day != 1 or not start < end <= start.replace(year=start.year+1):
        raise ValueError('年度统计区间无效')
    plans = plan_summary(departments, rows, start, end)
    details = {r['activity_id']: r for r in plans['details']}
    parks = sorted({d['park'] for d in departments})
    months = list(range(1,(end-timedelta(days=1)).month+1))
    coverage, quality, monthly = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    by_site = defaultdict(lambda: defaultdict(Counter))
    people = defaultdict(set)
    users, disciplines, categories = {}, defaultdict(Counter), defaultdict(Counter)
    courses, cross, course_titles = defaultdict(Counter), defaultdict(lambda:defaultdict(Counter)), {}
    activities, events, excluded = [], [], Counter()
    seen = set()
    for d in departments:
        for aid in d['ids']:
            row = rows[aid]
            p = row['activity']
            when = started_at(p)
            if aid in seen or when >= end or (p.get('createdAt') or '')[:10] >= end.date().isoformat():
                continue
            seen.add(aid)
            if row.get('history_unavailable') or row.get('no_learners') or not row['users']:
                if when >= start:
                    excluded['courses' if row.get('history_unavailable') else 'students'] += 1
                continue
            park, dept = d['park'], d['name']
            when_end = timestamp(p.get('endTime'))
            due = bool(when_end and when <= when_end < end)
            first = release_label(p)=='首考'
            group = retake_key(dept, row)
            events.append((when,aid,when_end,due,first,group))
            if when < start:
                continue
            activities.append(dict(id=aid,name=p['name'],department=dept,start=p['startTime'],end=p.get('endTime'),
                                   first=first,due=due,n=len(row['users'])))
            for c in (coverage[park],coverage['全国'],monthly[when.month]):
                c['first' if first else 'retry'] += 1
                c['all'] += len(row['users'])
                c['open'] += int(not due)
                c['unknown_end'] += int(not when_end or when_end < when)
            for area in (park,'全国'):
                people[area].update(u['userId'] for u in row['users'])
    for area, ids in people.items():
        coverage[area]['people'] = len(ids)

    # Per-learner rounds prevent one batch's success from closing another batch.
    # Use a unique earlier first exam with the same native time ID, department
    # and course set to reconcile different names. Do not merge parallel batches.
    slot_map = defaultdict(set)
    event_by_id = {e[1]:e for e in events}
    for d in departments:
        for _, slot, _ in schedules(d):
            linked = [event_by_id[k] for k in slot.get('activity_ids',[]) if k in event_by_id]
            for when, aid, _, _, first, group in linked:
                if not first and group[2]:
                    slot_map[aid].update(e[1] for e in linked if e[4] and e[0]<when
                                         and e[5][0]==group[0] and e[5][2]==group[2])
    current, groups = {}, defaultdict(list)
    first_rosters = {}
    evidence = Counter()
    chains, attempts = {}, defaultdict(Counter)
    for when,aid,finish,due,first,group in sorted(events):
        row = rows[aid]
        p = row['activity']
        special = p.get('onboarding')
        in_year = when >= start
        if first and not special:
            current[group] = aid
        elif not first and not special and len(slot_map[aid]) == 1:
            candidate = next(iter(slot_map[aid]))
            prior_group = event_by_id[candidate][5]
            if current.get(prior_group)==candidate and group!=prior_group:
                group = prior_group
                evidence['linked_titles'] += 1
        cycle = (group,current.get(group, 'unlinked'))
        if not first:
            groups[cycle].append((when, aid, {u['userId'] for u in row['users']}))
        if not due:
            continue
        if first:
            first_rosters[aid] = {u['userId']:u.get('isCompletion') for u in row['users']}
        if first and in_year:
            item = details[aid]
            disc, category = item['discipline'], item['category']
            ids = course_set(row)
            key = '课程'+ids[0] if len(ids)==1 else ('计划'+item['plan_ids'][0] if len(item['plan_ids'])==1 else '培训'+aid)
            course_titles[key] = item['project'] or p['name']
            for c in (disciplines[disc],categories[category],courses[key]):
                c['events'] += 1
        for u in row['users']:
            uid, result = u['userId'], u.get('isCompletion')
            site, dept = learner_affiliation(u, directory)
            if site not in parks and site != '海外':
                site = '地区待核实'
            name = u.get('name') or '未提供'
            if first and in_year:
                person = users.setdefault(uid,dict(name=name,dept=dept,site=site,stats=Counter(),subjects=set(),months=set()))
                person.update(dept=dept,site=site)
                for c in (person['stats'],quality[site],quality['全国'],by_site[site][when.month],
                          monthly[when.month],disciplines[disc],categories[category],courses[key],cross[key][site]):
                    add_attempt(c,u)
                if result is False:
                    if not absent(u) and not u.get('firstStudyTime') and not any(
                            isinstance(u.get(k), (int, float)) and u[k] > 0 for k in ('studyTime', 'studyNum')):
                        person['stats']['study_unknown'] += 1
                    person['subjects'].add(key)
                    person['months'].add(when.month)
            if first and special:
                current[group,uid] = aid
            origin = current.get((group,uid),'unlinked') if special else cycle[1]
            ident = (group,origin,uid)
            if first and result is not False:
                continue
            if not first and in_year:
                add_attempt(attempts['全部'],u)
                previous = first_rosters.get(origin,{}).get(uid)
                evidence['首考已合格' if previous is True else '首考未通过' if previous is False else '无明确首考结果'] += 1
            if ident not in chains and not first and in_year:
                add_attempt(attempts['未匹配首考未通过记录'],u)
            if ident not in chains and result is not False:
                continue
            chain = chains.setdefault(ident,dict(uid=uid,name=name,dept=dept,site=site,cycle=cycle,
                initial_id=aid,original=first and in_year,has_first=first,history=[],title=p['name'],initial=finish,first_when=when,
                streak=[],opened=None,closed=None,passed=None,attempts=0,latest=aid))
            if not first:
                chain['attempts'] += 1
                if in_year and (chain['has_first'] or chain['attempts']>1):
                    stage = str(min(4,chain['attempts'])) if chain['has_first'] else '未匹配首考未通过记录'
                    add_attempt(attempts[stage],u)
            if chain['passed']:
                continue
            if not first:
                chain['history'].append(result)
            if result is True:
                chain['passed'] = finish
                if chain['opened']:
                    chain['closed'] = finish
            elif result is False:
                chain['latest'] = aid
                chain['streak'].append(finish)
                if len(chain['streak'])==2 and not chain['opened']:
                    chain['opened'] = finish
            elif not chain['opened']:
                chain['streak'].clear()

    # Only include failures with a complete observation window in the 30-day rate.
    pending, resolved, tracked = [], [], []
    flows = defaultdict(Counter)
    funnel = [Counter() for _ in range(4)]
    for ch in chains.values():
        passed, initial, site = ch['passed'], ch['initial'], ch['site']
        def arrangement(deadline, last_id):
            limit = monday(deadline)+timedelta(days=14)
            roster = [(t,ids) for t,k,ids in groups[ch['cycle']] if k!=last_id and t.date()>=deadline.date()]
            own = [t for t,ids in roster if ch['uid'] in ids]
            if own:
                gap = (monday(own[0])-monday(deadline)).days//7
                return '按期安排' if gap<=1 else ('间隔两周' if gap==2 else '间隔三周以上')
            if limit>end.date():
                return '观察期未满'
            return '名单未见本人' if any(t.date()<limit for t,_ in roster) else '未查到安排'
        if ch['original']:
            for i, stage in enumerate(funnel):
                results = ch['history'][i:i+1] if i<3 else ch['history'][i:]
                stage['start'] += 1
                if not results:
                    stage['no_result'] += 1
                    break
                if True in results:
                    stage['pass'] += 1
                    break
                if results[-1] is not False:
                    stage['unknown'] += 1
                    break
                stage['fail'] += 1
            status = arrangement(initial,'')
            elapsed = max(0,(passed.date()-initial.date()).days) if passed else None
            for c in (quality[site],quality['全国']):
                c[status] += 1
                if passed:
                    c['recovered'] += 1
                if initial+timedelta(days=30)<end:
                    c['eligible'] += 1
                    c['within'] += int(bool(passed and passed <= initial+timedelta(days=30)))
            if passed:
                resolved.append(elapsed)
            else:
                users[ch['uid']]['stats']['pending'] += 1
            followup = dict(start=initial.date().isoformat(), site=site, status=status, days=elapsed)
            if status in ('未查到安排', '名单未见本人'):
                followup.update(activity_id=ch['initial_id'], name=ch['name'], dept=ch['dept'])
            tracked.append(followup)
        opened, closed = ch['opened'], ch['closed']
        if not opened or (closed and closed<start):
            continue
        for m in months:
            left = start.replace(month=m)
            right = min(end,left.replace(month=m%12+1,year=start.year+int(m==12)))
            f = flows[m]
            f['carry'] += int(opened<left and (not closed or closed>=left))
            f['new'] += int(left<=opened<right)
            f['resolved'] += int(bool(closed and left<=closed<right))
            f['pending'] += int(opened<right and (not closed or closed>=right))
        if not closed:
            streak = ch['streak']
            pending.append(dict(name=ch['name'],department=ch['dept'],site=site,course=ch['title'],
                first=streak[0].date().isoformat(),last=streak[-1].date().isoformat(),count=len(streak),
                days=(end.date()-opened.date()).days-1,carry=opened<start,
                status=arrangement(streak[-1],ch['latest'])))
    for m in months:
        for site in parks:
            by_site[site][m]
        monthly[m]
        flows[m]
    persons = [dict(name=x['name'],dept=x['dept'],site=x['site'],courses=len(x['subjects']),
                    months=len(x['months']),**x['stats']) for x in users.values()]
    persons.sort(key=lambda x:(-x.get('fail',0),-x['courses'],x['name']))
    return dict(year=start.year,start=start.isoformat(),end_exclusive=end.isoformat(),captured=datetime.now(TZ).isoformat(),
                scope='nationwide',plan_method='plan_id',parks=parks,months=months,departments=len(departments),
                coverage=coverage,quality=quality,monthly=monthly,by_site=by_site,plans=plans,activities=activities,
                personnel=persons,disciplines=disciplines,categories=categories,courses=courses,titles=course_titles,
                cross=cross,attempts=attempts,tracked=tracked,evidence=evidence,funnel=funnel,resolved=resolved,flows=flows,
                issues=sorted(pending,key=lambda x:-x['days']),excluded=excluded)
