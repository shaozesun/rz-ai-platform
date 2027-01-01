"""Collect a declared park scope, preserving per-department plan evidence."""
import asyncio
import json
import os
from pathlib import Path
from datetime import datetime
from urllib.parse import urlsplit, parse_qsl
from .plan_links import load_links, plan_years, reconcile
from .client import get, TrainingError
from .summary import TZ, list_plans, collect, reporting_week
from .plan_timing import fetch_plans
from .retake_history import collect_history


async def collect_park(filename, start, end, *, checkpoint_dir='.local/park-collection', scope_id='langfang_park', include_previous=False):
    scopes = json.loads(Path(filename).read_text())
    gate = asyncio.Semaphore(3)
    async def department(scope):
        async with gate:
            cache = Path(checkpoint_dir) / f"{start.date()}-{scope['category_id']}.json"
            if os.environ.get('TRAINING_PARK_RESUME') == '1' and cache.exists():
                cached = json.loads(cache.read_text())
                cached['scope'] = scope
                if cached['snapshot'].get('selection_field') != 'startTime':
                    cached['snapshot'] = await collect(scope['category_id'], start, end, plans=cached['plans'])
                    cache.write_text(json.dumps(cached, ensure_ascii=False));cache.chmod(0o600)
                return cached
            checks = {}
            for kind, key in [('annual', 'annual_url'), ('activities', 'activities_url')]:
                u = urlsplit(scope[key])
                if u.scheme != 'https' or u.netloc != 'api.ddbes.com':
                    raise TrainingError('园区接口地址不符')
                d = await get(u.path, dict(parse_qsl(u.query, keep_blank_values=True)))
                if not isinstance(d, dict) or not isinstance(d.get('total'), int):
                    raise TrainingError('部门接口核对失败')
                checks[kind] = d['total']
            plans = await list_plans(scope['category_id'])
            snapshot = await collect(scope['category_id'], start, end, plans=plans)
            annual = await fetch_plans(scope['category_id'], plan_years(start, end))
            result = dict(scope=scope, checks=checks, plans=plans, snapshot=snapshot, annual=annual)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(result,ensure_ascii=False));cache.chmod(0o600)
            print(f"Verified {scope['name']}: annual={len(annual['items'])}, weekly={len(snapshot['activities'])}",flush=True)
            return result
    departments = await asyncio.gather(*(department(s) for s in scopes))
    plans, rows, excluded, scopes_for_audit = {}, {}, {}, []
    for d in departments:
        name=d['scope']['name']
        for p in d['plans']: plans[p['id']]={**p, 'report_department': name}
        for key in ('activities','out_of_period_activities'):
            for row in d['snapshot'].get(key,[]):
                aid=row['activity']['id']
                if aid not in rows: rows[aid]=row
                if d['scope'].get('park'):
                    rows[aid]['activity']['report_park'] = d['scope']['park']
                rows[aid].setdefault('source_departments',[])
                if name not in rows[aid]['source_departments']:rows[aid]['source_departments'].append(name)
        for row in d['snapshot'].get('excluded_activities',[]):excluded[row['activity']['id']]=row
        scopes_for_audit.append(dict(**d['scope'], annual=d['annual'], listed=d['plans'],
                                     ids=[r['activity']['id'] for r in d['snapshot']['activities']]))
    snapshot = reporting_week(dict(category_id=scope_id,start=start.isoformat(),end_exclusive=end.isoformat(),
            snapshot_at=datetime.now(TZ).isoformat(),activities=list(rows.values()),excluded_activities=list(excluded.values())))
    snapshot['park_overview'] = []
    from .summary import facts
    for park_name in sorted({d['scope'].get('park', '廊坊') for d in departments}):
        subset = {**snapshot, 'activities': [r for r in snapshot['activities'] if r['activity'].get('report_park', '廊坊') == park_name]}
        snapshot['park_overview'].append(dict(park=park_name, **facts(subset)))
    snapshot['department_checks']=[dict(name=d['scope']['name'], category_id=d['scope']['category_id'],
        supplied_url_totals=d['checks'],annual_count=len(d['annual']['items']),weekly_count=len(d['snapshot']['activities'])) for d in departments]
    snapshot['no_plan_departments']=[d['scope']['name'] for d in departments if not d['annual']['items']]
    snapshot['annual_plan']={'departments':[dict(name=d['scope']['name'],**d['annual']) for d in departments]}
    evidence = {**rows, **excluded}
    await load_links(scopes_for_audit, plans, evidence, start, end, get)
    snapshot['publication_timing'] = reconcile(scopes_for_audit, evidence, start, end)
    for d in departments:
        for plan in d['plans']:
            if plans[plan['id']].get('onboarding'):
                plan['onboarding'] = True
    if include_previous:
        from .comparison import previous_week
        snapshot['previous_week'] = await previous_week(snapshot, departments)
    from .summary import published_count
    snapshot['published_count'] = await published_count(list(plans.values()), start, end, [*snapshot['activities'], *snapshot['excluded_activities']])
    snapshot['retake_history']=await collect_history(snapshot,list(plans.values()))
    return snapshot
