"""Resolve missing trainee locations for one report run, without a persistent roster."""
import asyncio
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime
from urllib.parse import quote

import httpx

from .analysis import phase
from .client import TrainingError, _account_login


logger = logging.getLogger(__name__)
UNKNOWN = '地区待核实'
PARK_CODES = {'HZ': '惠州', 'CQ': '重庆', 'PH': '平湖', 'FS': '佛山', 'LF': '廊坊'}


def location_hint(value):
    """A central publisher may train employees at another park."""
    value = value.strip() if isinstance(value, str) else ''
    cities = {city for city in PARK_CODES.values() if city in value}
    if '海外' in value:
        cities.add('海外')
    if cities:
        return next(iter(cities)) if len(cities) == 1 else None
    match = re.match(r'^(HZ|CQ|PH|FS|LF)(?=[A-Z]\d)', value.upper())
    return PARK_CODES[match[1]] if match else None


def match_profile(uid, name, candidates, organizations):
    matches = [r for r in candidates if isinstance(r, dict) and str(r.get('kingdeeUid')) == uid]
    if len(matches) != 1 or matches[0].get('name') != name:
        return None, 'identity'
    person = matches[0]
    company = person.get('companyId')
    dept = person.get('ownDeptId')
    if company not in organizations or dept not in organizations[company]['departments']:
        return None, 'organization'
    org = organizations[company]
    park = org['park']
    garden = (person.get('garden') or '').strip()
    # Free text can contain a building, a department or a site such as 廊坊A8园区.
    hint = location_hint(garden)
    if not hint and garden.endswith('园区'):
        hint = garden.removesuffix('园区')
    entry = dict(name=name, department=org['departments'][dept], park=park)
    if hint and hint != park:
        return None, 'conflict'
    return entry, 'verified'


async def _get(client, path, kind, **params):
    try:
        response = await client.get(path, params=params)
        if response.is_server_error:
            raise TrainingError('人员接口服务器错误')
        body = response.json()
    except (httpx.RequestError, ValueError):
        raise TrainingError('人员归属接口请求或响应解析失败') from None
    # This endpoint also returns code 0 / 服务器错误 when a name has no match.
    if (path.startswith('/user/info/v2/') and response.is_success and isinstance(body, dict)
            and body.get('code') == 0 and body.get('msg') == '服务器错误'):
        return []
    if (not response.is_success or not isinstance(body, dict) or body.get('code') != 1
            or not isinstance(body.get('data'), kind)):
        raise TrainingError('人员归属接口未返回预期数据，请检查账号权限')
    return body['data']


async def organizations_for(client, parks):
    organizations = {}
    for company in await _get(client, '/authority/userrole/v1/current/company', list):
        if not isinstance(company, dict):
            continue
        park = (company.get('gardenName') or '').strip().removesuffix('园区')
        cid = company.get('companyId')
        if not cid or park not in parks:
            continue
        info = await _get(client, '/authority/userrole/v2/current/permission', dict, companyId=cid)
        if info.get('companyId') != cid or not isinstance(info.get('deptPermissionVOList'), list):
            raise TrainingError('人员归属接口返回的公司与请求不一致')
        departments = {d['deptId']: d['deptName'] for d in info['deptPermissionVOList']
                       if isinstance(d, dict) and d.get('deptId') and d.get('deptName')}
        organizations[cid] = dict(park=park, departments=departments)
    if not organizations:
        raise TrainingError('账号未返回统计范围内的园区')
    return organizations


def recorded_park(user):
    """Use only fields belonging to this participant in this particular exam."""
    sites = {location_hint(user.get(k)) for k in ('deptName', 'garden', 'gardenName', 'parkName')}
    sites.discard(None)
    return next(iter(sites)) if len(sites) == 1 else None


def learner_affiliation(user, directory):
    dept = (user.get('deptName') or '').strip()
    site = recorded_park(user)
    if not site:
        entry = (directory or {}).get(str(user.get('userId')))
        if entry and entry['name'] == (user.get('name') or '').strip():
            site = entry['park']
            dept = dept or entry.get('department')
    return site or UNKNOWN, dept or '部门待核实'


async def load_directory(rows, *, failures_only=False, transport=None):
    """Deduplicate lookups within this collection only. Never reuse a previous report."""
    from config.settings import settings

    grouped = defaultdict(set)
    for row in rows:
        for user in row.get('users', []):
            if failures_only and user.get('isCompletion') is not False:
                continue
            if recorded_park(user):
                continue
            uid = str(user.get('userId') or '')
            name = (user.get('name') or '').strip()
            if uid.isdecimal() and name and name not in ('.', '..') and '/' not in name and '\\' not in name:
                grouped[name].add(uid)
    if not grouped:
        return {}
    if settings.TRAINING_AUTH_MODE != 'mgmt_person':
        logger.warning('未配置管理平台登录，缺少地区的参训记录保留待核实')
        return {}

    directory = {}
    outcomes = Counter()
    try:
        endpoint, token, data, private_http = await _account_login(settings, transport)
        user = data.get('user') if isinstance(data, dict) else None
        if not isinstance(user, dict) or not user.get('deptId'):
            raise TrainingError('管理平台未返回当前账号部门')
        async with httpx.AsyncClient(base_url=endpoint.removesuffix('/user/login/v1'),
                                     headers={'token': token, 'Deptid': str(user['deptId'])},
                                     trust_env=not private_http, follow_redirects=False,
                                     timeout=settings.TRAINING_TIMEOUT, transport=transport) as client:
            organizations = await organizations_for(client, {*PARK_CODES.values(), '海外'})
            # Bound concurrent requests and avoid a burst of profile calls on large annual runs.
            async def fetch(name, ids):
                path = '/user/info/v2/' + quote(name, safe='')
                try:
                    candidates = await _get(client, path, list)
                except TrainingError:
                    outcomes['unavailable'] += len(ids)
                    return False
                for uid in ids:
                    entry, reason = match_profile(uid, name, candidates, organizations)
                    outcomes[reason] += 1
                    if entry:
                        directory[uid] = entry
                return True

            items = list(grouped.items())
            for i in range(0, len(items), 3):
                if i:
                    await asyncio.sleep(.3)
                ok = await asyncio.gather(*(fetch(name, ids) for name, ids in items[i:i+3]))
                if not any(ok):
                    raise TrainingError('人员归属查询不可用')
    except TrainingError:
        logger.warning('实时人员归属核对未完成，未核实的参训人员保留待核实')
    logger.info('本次培训人员归属实时核对结果 %s', dict(outcomes))
    return directory


async def resolve_weekly(snapshot):
    """Only expired exams can contribute to the two weekly name lists."""
    history = snapshot.get('retake_history') or {}
    as_of = datetime.fromisoformat(snapshot['snapshot_at'])
    week_ids = {r['activity']['id'] for r in snapshot['activities']}
    rows = snapshot['activities'] + history.get('records', [])
    due = [row for row in rows if row['activity']['id'] in week_ids
           and phase(row['activity'], as_of) == '已到期']
    directory = await load_directory(due, failures_only=True)
    for row in rows:
        for user in row['users']:
            # Old weekly snapshots may already have derived fields. Never read them as evidence.
            user.pop('personnel_park', None)
            user.pop('personnel_department', None)
            if site := recorded_park(user):
                user['personnel_park'] = site
    for row in due:
        for user in row['users']:
            if user.get('isCompletion') is False:
                site, dept = learner_affiliation(user, directory)
                user['personnel_park'] = site
                if not user.get('deptName'):
                    user['personnel_department'] = dept
