"""Reconcile first exams and scheduled slots independently via native plan IDs."""
import asyncio
from collections import Counter, defaultdict
from datetime import date, timedelta

from .client import TrainingError, get
from .plan_timing import label, monday, normalized, name_matches
from .summary import ONBOARDING_CATEGORY, collect_details, release_label, started_at


def plan_years(start, end):
    return range((start - timedelta(weeks=4)).year, (end + timedelta(weeks=4)).year + 1)


def first(row):
    return (bool(row['users']) and not row.get('no_learners') and not row.get('history_unavailable')
            and release_label(row['activity']) == '首考')


def audit_projects(dept):
    # 廊坊客户服务部有独立计划和时间 ID，运维部的同名占位不重复考核。
    for project in dept['annual']['items']:
        if (str(dept['category_id']) == '2598589222428345341'
                and project['projectName'].strip() in {'信息安全培训', '客户服务培训'}):
            continue
        yield project


def schedules(dept):
    for project in audit_projects(dept):
        for slot in project.get('yearPlanTableTimeVos', []):
            yield project, slot, monday(started_at(slot))


async def load_links(departments, plans, rows, start, end, request=get):
    """Read nearby weeks first, then search remaining annual slots for unmatched exams."""
    gate = asyncio.Semaphore(4)
    extra = set()

    async def read(project, slot, day):
        rid, tid = str(project['id']), str(slot['id'])
        if not rid.isdigit() or not tid.isdigit():
            raise TrainingError('年度计划或时间安排 ID 无效')
        path = f'/training/backend/v1/year-plan-table/{rid}/time/{tid}'
        for attempt in range(3):
            try:
                async with gate:
                    data = await request(path, {})
                break
            except TrainingError as exc:
                if attempt == 2 or not any(k in str(exc) for k in ('网络请求失败', 'HTTP 5', 'HTTP 429')):
                    raise
                await asyncio.sleep(2 ** (attempt + 1))
        if (not isinstance(data, dict) or str(data.get('id')) != tid
                or str(data.get('yearPlanTableId')) != rid
                or not isinstance(data.get('yearPlanTableTimeLinks'), list)):
            raise TrainingError(f'计划时间详情不完整或关联错误，时间 ID {tid}')
        links = data['yearPlanTableTimeLinks']
        if any(str(link.get('yearPlanTableTimeId')) != tid for link in links):
            raise TrainingError(f'培训关联记录与计划时间不一致，时间 ID {tid}')
        slot['activity_ids'] = sorted({str(x['planId']) for x in links if x.get('planId')})
        slot['link_count'] = len(links)
        if start.date() <= day < end.date():
            extra.update(slot['activity_ids'])

    async def department(d):
        pending = {k for k in d['ids'] if first(rows[k]) and start <= started_at(rows[k]['activity']) < end}
        near, far = [], []
        for item in schedules(d):
            day = item[2]
            onboarding = (d['category_id'] == ONBOARDING_CATEGORY
                          and item[0]['projectName'].strip() == '新员工入职培训')
            if onboarding or start.date()-timedelta(weeks=4) <= day < end.date()+timedelta(weeks=4):
                near.append(item)
            else:
                far.append(item)
        await asyncio.gather(*(read(*item) for item in near))
        for _, slot, _ in near:
            pending.difference_update(slot['activity_ids'])
        if pending:
            await asyncio.gather(*(read(*item) for item in far))

    await asyncio.gather(*(department(d) for d in departments))
    for d in departments:
        if d['category_id'] != ONBOARDING_CATEGORY:
            continue
        for project, slot, _ in schedules(d):
            if project['projectName'].strip() != '新员工入职培训':
                continue
            for aid in slot['activity_ids']:
                if aid in plans:
                    plans[aid]['onboarding'] = True
                if aid in rows:
                    rows[aid]['activity']['onboarding'] = True
    # A plan week can include exams outside the reporting period, including next month.
    missing = [plans[k] for k in sorted(extra) if k in plans and k not in rows]
    for i in range(0, len(missing), 30):
        for row in await collect_details(missing[i:i+30], request=request):
            rows[row['activity']['id']] = row
    for d in departments:
        for _, slot, day in schedules(d):
            if start.date() <= day < end.date():
                slot['retake_ids'] = [k for k in slot['activity_ids'] if k in plans
                                      and release_label(plans[k]) == '补考']


def resolve_start_week(item, candidate_weeks):
    """Classify timing only. Never create a native link or change a plan slot."""
    if item['status'] != '待确认':
        return
    actual = item['published_week']
    linked = item['planned_weeks']
    if linked:
        if actual not in linked:
            item['reason'] = '关联多个计划周，实际开始周均未命中，请确认应对应的计划周'
            return
        item.update(status='符合', direction='按期', match_basis='multiple_weeks',
                    reason=f'实际开始周 {actual} 命中多个关联计划周之一，其他周独立核对')
    elif candidate_weeks:
        item['candidate_weeks'] = sorted(candidate_weeks)
        if actual in candidate_weeks:
            item.update(status='符合', direction='按期', match_basis='name_week',
                        reason=f'未关联培训 ID，同部门同名项目计划周与实际开始周 {actual} 一致')
        else:
            item['reason'] = '未关联培训 ID，同部门有同名项目，但实际开始周未命中计划周，请核实对应安排'


def match_note(details):
    counts = Counter(r.get('match_basis') for r in details)
    notes = []
    if counts['name_week']:
        notes.append(f"{counts['name_week']} 场未关联，按同部门、同名、同周认定时间符合，不补记计划反馈")
    if counts['multiple_weeks']:
        notes.append(f"{counts['multiple_weeks']} 场命中多个关联周之一，其余计划周独立核对")
    return '按期首考中，' + '。'.join(notes) + '。' if notes else ''


def reconcile(departments, rows, start, end):
    sources, links, slots = {}, defaultdict(list), {}
    catalog = {d["name"]: list(audit_projects(d)) for d in departments}
    for d in departments:
        for aid in d['ids']:
            row = rows[aid]
            if first(row) and start <= started_at(row['activity']) < end:
                sources.setdefault(aid, d['name'])
        for project, slot, day in schedules(d):
            for aid in slot.get('activity_ids', []):
                links[aid].append((project, slot, day))
            if not start.date() <= day < end.date():
                continue
            if 'activity_ids' not in slot:
                raise TrainingError('缺少年度计划时间详情，无法判断落实情况')
            name = project['projectName']
            # Only group duplicate scheduled topics. Never infer activity links by title.
            key = (d['category_id'], normalized(name) or project['id'], day)
            item = slots.setdefault(key, dict(department=d['name'], park=d.get('park','廊坊'),
                project=name, date=day.isoformat(), time_ids=[], activity_ids=[], link_count=0, retake_ids=[]))
            item['reported'] = bool(item.get('reported') or slot.get('isLink'))
            item['time_ids'].append(slot['id'])
            item['activity_ids'].extend(slot['activity_ids'])
            item['retake_ids'].extend(slot.get('retake_ids', []))
            item['link_count'] += slot.get('link_count', 0)

    details = []
    ordered = sorted(sources, key=lambda aid: (sources[aid], rows[aid]['activity']['startTime'], aid))
    for aid in ordered:
        dept = sources[aid]
        p = rows[aid]['activity']
        week = monday(started_at(p))
        matches = links[aid]
        weeks = sorted({day for _, _, day in matches})
        projects = {r['id']:r for r, _, _ in matches}
        names = list(dict.fromkeys(r['projectName'] for r in projects.values()))
        disciplines = {r.get('discipline') or '未分类' for r in projects.values()}
        status, direction, reason = '待确认', '', '未找到培训 ID 对应的年度计划'
        candidates = []
        if not weeks:
            candidates = name_matches(p['name'], catalog[dept])

        if len(weeks) == 1:
            direction = '按期' if week == weeks[0] else ('提前' if week < weeks[0] else '延迟')
            status = '符合' if direction == '按期' else '不符合'
            reason = f'计划 {label(weeks[0])}，实际开始 {label(week)}，{direction}'
        details.append(dict(activity_id=aid, department=dept, training_name=p['name'],
            creator=p.get('createUserName') or '未提供', published_at=p['startTime'],
            published_week=label(week), planned_weeks=[label(w) for w in weeks],
            project=' / '.join(names), plan_ids=list(projects), time_ids=[s['id'] for _,s,_ in matches],
            discipline=next(iter(disciplines)) if len(disciplines)==1 else '未分类',
            status=status, direction=direction, reason=reason))

        item = details[-1]
        if candidates:
            item['candidate_projects'] = sorted({r['projectName'] for r in candidates})
        candidate_weeks = {label(monday(started_at(slot))) for r in candidates
                           for slot in r.get('yearPlanTableTimeVos', [])}
        resolve_start_week(item, candidate_weeks)
        if candidates and item['status'] == '待确认':
            item['reason'] += '。同名候选为' + '、'.join(item['candidate_projects'])

    # Plan feedback is independent of first-exam timing.
    candidates = defaultdict(list)
    for d in departments:
        for p in d.get('listed', []):
            if p['id'] in rows and not first(rows[p['id']]):
                continue
            if release_label(p) == '首考' and start.date().isoformat() <= (p.get('createdAt') or '')[:10] < end.date().isoformat():
                candidates[d['name']].append(p['name'])
    for aid, dept in sources.items():
        candidates[dept].append(rows[aid]['activity']['name'])

    for (_, _, day), item in slots.items():
        original = [rows[k] for k in item['activity_ids'] if k in rows]
        ids = item['activity_ids'] = sorted({k for k in item['activity_ids']
            if k not in rows or (rows[k]['users'] and not rows[k].get('history_unavailable') and not rows[k].get('no_learners'))})
        retakes = item['retake_ids'] = sorted(set(item['retake_ids']).intersection(ids))
        exams = [rows[k]['activity'] for k in ids if k in rows and first(rows[k])]
        starts = sorted({p['startTime'] for p in exams})
        weeks = {monday(started_at(p)) for p in exams}
        if day in weeks:
            status = '按期'
        elif set(ids).difference(rows, retakes):
            status = '关联培训不可查'
        elif weeks:
            status = '提前' if max(weeks)<day else ('延迟' if min(weeks)>day else '提前及延迟')
        elif not ids and any(r.get('source_message') == '计划没有包含任何课程' for r in original):
            status = '课程缺失'
        elif not ids and original:
            status = '学员缺失'
        elif not ids and (item['reported'] or item['link_count']):
            status = '已反馈待核实'
        elif not ids:
            topic = normalized(item['project'])
            status = ('同名待核实' if topic and any(topic in normalized(n) for n in candidates[item['department']])
                      else '未发布')
        elif set(ids) == set(retakes):
            status = '仅补考'
        else:
            status = '关联培训不可查'
        item.update(status=status, starts=starts)
    counts = Counter(i['status'] for i in details)
    ordered_slots = sorted(slots.values(), key=lambda i: (i['date'], i['department'], i['project']))
    return dict(method='plan_id', total=len(details), details=details, slots=ordered_slots,
                matched=counts['符合'], mismatched=counts['不符合'], unconfirmed=counts['待确认'])


def slot_reason(slot, period):
    week = date.fromisoformat(slot['date']).isocalendar().week
    if slot.get('overlap'):
        return f"本部门未反馈。{slot['overlap'][0]}同周开展同类培训，部分人员重合，需核实覆盖范围。"
    reasons = {
        '未发布': f'应于第{week}周发布，年度计划未反馈，截至本{period}末未发布培训。',
        '课程缺失': '课程缺失。年度计划已有反馈，但关联培训未配置课程。',
        '学员缺失': '关联培训没有学员，未计入首考。',
        '已反馈待核实': '年度计划已有反馈，但没有关联培训 ID，无法核对课程。',
        '同名待核实': '本部门有同主题首考，但计划未关联，需核实是否漏填反馈。',
        '仅补考': '仅找到补考，未查到首考。',
        '关联培训不可查': '已有培训关联，但未取得培训详情。',
    }
    return reasons.get(slot['status'], '缺少核对依据，需核实培训关联。')


def slot_counts(slots):
    counts = Counter(i['status'] for i in slots)
    deviation = sum(counts[k] for k in ('提前','延迟','提前及延迟'))
    values = [counts['按期'], deviation, counts['仅补考'], counts['课程缺失'], counts['未发布']]
    return [len(slots), *values, len(slots) - sum(values)]


def plan_tables(details, slots, parks=()):
    """Use the same denominators and headings in both reports."""
    def rate(n, total):
        return f'{n/total:.2%}' if total else '—'

    counts = Counter(i['direction'] for i in details)
    headings = ['首考场次', '按期', '提前', '延迟']
    values = [len(details), counts['按期'], counts['提前'], counts['延迟']]
    if counts['']:
        headings.append('待确认')
        values.append(counts[''])
    headings.append('符合率')
    values.append(rate(counts['按期'], len(details)))
    columns = ['计划项数', '按期', '时间偏差', '仅补考', '课程缺失', '未发布', '其他待核实']
    rows = [slot_counts([i for i in slots if i['park']==park]) for park in parks] + [slot_counts(slots)]
    for idx in reversed(range(3, len(columns))):
        if not rows[-1][idx]:
            columns.pop(idx)
            for row in rows:
                row.pop(idx)
    columns.append('按期率')
    for row in rows:
        row.append(rate(row[1], row[0]))
    if parks:
        columns.insert(0, '园区')
        for park, row in zip([*parks, '全国'], rows):
            row.insert(0, park)
    return headings, values, columns, rows
