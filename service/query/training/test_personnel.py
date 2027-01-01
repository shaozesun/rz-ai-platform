import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from .analysis import analyze
from .monthly import build_month
from .personnel import UNKNOWN, learner_affiliation, match_profile, load_directory, resolve_weekly
from .test_monthly import record, END
from .yearly import build_year


ORG = {'c': dict(park='佛山', departments={'d': '客服部'})}
PROFILE = dict(kingdeeUid='1', name='学员', garden=None, companyId='c', ownDeptId='d')
DIRECTORY = {'1': dict(name='学员', park='佛山')}


class PersonnelTests(unittest.IsolatedAsyncioTestCase):
    def test_same_name_does_not_authorize_a_match(self):
        for data, reason in [
            ([dict(PROFILE, kingdeeUid='2')], 'identity'),
            ([dict(PROFILE, name='另一人')], 'identity'),
            ([PROFILE, PROFILE], 'identity'),
            ([dict(PROFILE, ownDeptId='other')], 'organization'),
            ([dict(PROFILE, companyId='other')], 'organization'),
        ]:
            self.assertEqual(match_profile('1', '学员', data, ORG), (None, reason))

    def test_conflicting_garden_blocks_publisher_inference(self):
        entry, reason = match_profile('1', '学员', [dict(PROFILE, garden='惠州园区')], ORG)
        self.assertEqual((entry, reason), (None, 'conflict'))
        entry, reason = match_profile('1', '学员', [dict(PROFILE, garden='佛山A1园区')], ORG)
        self.assertEqual((reason, entry['park']), ('verified', '佛山'))

    def test_directory_does_not_override_historical_department(self):
        user = dict(userId=1, name='学员', deptName='重庆A2分部')
        self.assertEqual(learner_affiliation(user, DIRECTORY), ('重庆', '重庆A2分部'))
        self.assertEqual(learner_affiliation(dict(userId=2, name='学员'), DIRECTORY)[0], UNKNOWN)
        self.assertEqual(learner_affiliation(dict(userId=1, name='另一人'), DIRECTORY)[0], UNKNOWN)

    async def test_recorded_park_needs_no_login(self):
        users = [dict(userId=1, name='学员', deptName='重庆A2分部'), dict(userId=2, name='另一人', garden='佛山园区')]
        with patch('service.query.training.personnel._account_login') as login:
            self.assertEqual(await load_directory([dict(users=users)]), {})
            login.assert_not_called()

    async def test_live_lookup_once_per_name_per_run_and_strict_id(self):
        calls = []
        park = '佛山'
        def respond(req):
            calls.append(req.url.path)
            self.assertEqual(req.headers['token'], 'management')
            if req.url.path.endswith('/company'):
                data = [dict(companyId='c', gardenName=park+'园区')]
            elif req.url.path.endswith('/permission'):
                self.assertEqual(req.url.params['companyId'], 'c')
                data = dict(companyId='c', deptPermissionVOList=[dict(deptId='d', deptName='客服部')])
            else:
                self.assertEqual(req.url.path, '/center/user/info/v2/学员')
                data = [dict(PROFILE, kingdeeUid='2'), dict(PROFILE, garden='A5', phone='private')]
            return httpx.Response(200, json=dict(code=1, data=data))

        settings = SimpleNamespace(TRAINING_AUTH_MODE='mgmt_person', TRAINING_TIMEOUT=1)
        login = ('https://example.test/center/user/login/v1', 'management', {'user': {'deptId':'d'}}, False)
        participant = dict(userId='1', name='学员', deptName='A2分部', personnel_park='旧值')
        local = dict(participant, deptName='廊坊A1分部')
        users = [participant, local, dict(participant, userId='3'), dict(participant, userId='2'),
                 dict(userId='4', name='不应查', deptName='惠州A2分部')]
        rows = [dict(users=users), dict(users=[participant])]
        transport = httpx.MockTransport(respond)
        with patch('config.settings.settings', settings), patch(
                'service.query.training.personnel._account_login', return_value=login) as auth:
            first = await load_directory(rows, transport=transport)
            self.assertEqual(len(calls), 3)
            self.assertEqual(set(first), {'1', '2'})
            self.assertEqual(first['1'], dict(name='学员', park='佛山', department='客服部'))
            self.assertEqual(learner_affiliation(participant, first), ('佛山', 'A2分部'))
            self.assertEqual(learner_affiliation(local, first), ('廊坊', '廊坊A1分部'))
            self.assertEqual(learner_affiliation(dict(userId=1, name='学员'), first), ('佛山', '客服部'))
            park = '重庆'
            second = await load_directory(rows, transport=transport)
            self.assertEqual(learner_affiliation(participant, second), ('重庆', 'A2分部'))
            self.assertEqual(first['1']['park'], '佛山')
            self.assertEqual(auth.await_count, 2)
            self.assertEqual(len(calls), 6)

    async def test_weekly_rechecks_snapshot_and_retake_history_on_failure(self):
        user = dict(userId='1', name='学员', isCompletion=False, personnel_park='佛山', personnel_department='旧部门')
        activity = record('a', '2026-11-01')['activity']
        snapshot = dict(activities=[dict(activity=activity, users=[user])], snapshot_at=END.isoformat(),
                        retake_history=dict(records=[dict(activity=activity, users=[dict(user)])]))
        from .client import TrainingError
        with patch('service.query.training.personnel._account_login', side_effect=TrainingError('offline')), \
                self.assertLogs('service.query.training.personnel', level='WARNING'):
            await resolve_weekly(snapshot)
        self.assertEqual(user['personnel_park'], UNKNOWN)
        self.assertEqual(user['personnel_department'], '部门待核实')
        self.assertEqual(snapshot['retake_history']['records'][0]['users'][0], user)

    async def test_weekly_does_not_request_profiles_for_passed_or_open_exams(self):
        passed = record('a', '2026-11-01', passed=True)
        active = record('b', '2026-11-29', finish='2026-12-07')
        with patch('service.query.training.personnel._account_login') as login:
            await resolve_weekly(dict(activities=[passed, active], snapshot_at=END.isoformat()))
            login.assert_not_called()

    def test_no_publisher_or_title_fallback(self):
        row = record('a', '2026-11-01', 'HZA2-消防培训')
        dept = dict(park='廊坊', name='廊坊 / A2', category_id='1', annual=dict(items=[]), ids=['a'])
        annual = build_year(END.replace(month=1), END, [dept], {'a': row}, directory={})
        self.assertEqual(annual['personnel'][0]['site'], UNKNOWN)
        self.assertEqual(annual['quality'][UNKNOWN]['fail'], 1)
        month = build_month(END, [dept], {'a': row}, directory={})
        self.assertEqual(month['outstanding'][0]['personnel_park'], UNKNOWN)
        self.assertEqual(month['outstanding'][0]['department'], '部门待核实')

    def test_report_assigns_person_but_preserves_publishing_park(self):
        rows = {'a':record('a','2026-11-01'), 'b':record('b','2026-11-08','水泵维护培训补考1')}
        for row in rows.values():
            row['users'][0]['deptName'] = '客服部'
        depts = [dict(park='廊坊', name='廊坊 / 运维部', category_id='1', annual=dict(items=[]), ids=['a','b']),
                 dict(park='佛山', name='佛山 / 客服部', category_id='2', annual=dict(items=[]), ids=[])]
        annual = build_year(END.replace(month=1), END, depts, rows, directory=DIRECTORY)
        self.assertEqual(annual['coverage']['廊坊']['first'], 1)
        self.assertEqual(annual['quality']['佛山']['fail'], 1)
        self.assertEqual(annual['personnel'][0]['site'], '佛山')
        self.assertEqual(annual['issues'][0]['site'], '佛山')
        overseas = build_year(END.replace(month=1), END, depts, rows,
                              directory={'1': dict(name='学员', park='海外')})
        self.assertEqual(overseas['quality']['海外']['fail'], 1)
        self.assertEqual(overseas['parks'], annual['parks'])
        self.assertEqual(overseas['coverage'], annual['coverage'])
        monthly = build_month(END, depts, rows, directory=DIRECTORY)
        self.assertEqual(monthly['issues'][0]['personnel_park'], '佛山')
        self.assertEqual(monthly['outstanding'][0]['personnel_park'], '佛山')
        row = rows['a']
        row['activity'].update(report_park='廊坊', createdAt='2026-11-01 00:00:00')
        row['users'][0]['personnel_park'] = '佛山'
        weekly = analyze(dict(start=END.replace(month=11).isoformat(), end_exclusive=END.isoformat(),
                              snapshot_at=END.isoformat(), activities=[row]))
        self.assertEqual(weekly['pending'][0]['dept'], '佛山 / 客服部')
