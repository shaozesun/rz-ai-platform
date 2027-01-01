import unittest
from datetime import datetime, timezone

from .client import TrainingNoLearners
from .retake_history import collect_history, tracking_table, unresolved_history
from .test_analysis import row, snapshot


def attempt(aid, name, date, results):
    r = row(aid, name, results)
    r['activity']['createdAt'] = date
    r['activity']['startTime'] = date
    return r


class RetakeHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def gather_history(self, rows, seeds, outside=None, invalid=()):
        calls = []
        indexed = {r['activity']['id']: r for r in rows}

        async def request(path, params):
            aid = path.split('/')[-2]
            calls.append((aid, params['page']))
            if aid in invalid:
                raise TrainingNoLearners()
            r = indexed[aid]
            # Force pagination to test retention of every person's status.
            return dict(plan={'id': aid}, userStatisticsCount=len(r['users']),
                        courseRecordList=r.get('courses',[]),
                        userStatisticsList=r['users'][params['page']-1:params['page']])

        s = snapshot(seeds)
        s['out_of_period_activities'] = outside or []
        result = await collect_history(s, [r['activity'] for r in rows], request=request)
        return result, calls

    async def test_onboarding_second_round_is_first_repeat(self):
        rows = [attempt('a','第二批补考-岗位职责','2026-11-16 08:00:00',[('u',False)]),
                attempt('b','补考 2-岗位职责','2026-11-23 08:00:00',[('u',False),('v',False)])]
        for r in rows:
            r['activity'].update(onboarding=True,endTime='2026-11-27 09:00:00')
            r['courses']=[dict(course=dict(id=1))]
        h,_ = await self.gather_history(rows,[rows[-1]])
        h['snapshot_at']='2026-11-30T08:00:00+08:00'
        self.assertEqual(unresolved_history(h)['groups'][0]['unresolved_user_ids'],['u'])

    async def test_cross_week_all_attempts_and_pending_people_paginated(self):
        rows = [attempt('first', 'A1水泵（46周）', '2026-11-09 08:00:00', [('u1', False), ('u2', False)]),
                attempt('r1', 'A1水泵（46周）（重考1）', '2026-11-16 08:00:00', [('u1', True), ('u2', False)]),
                attempt('r2', 'A1水泵（46周）（重考2）', '2026-11-23 08:00:00', [('u2', False), ('u3', None)]),
                attempt('future', 'A1水泵（46周）（重考3）', '2026-11-30 08:00:00', [('u2', True)]),
                attempt('other', 'A2水泵（46周）', '2026-11-09 08:00:00', [('u1', False)]),
                attempt('week', 'A1水泵（45周）', '2026-11-02 08:00:00', [('u1', False)])]
        h, calls = await self.gather_history(rows, [rows[2]])
        g = h['groups'][0]
        self.assertEqual(g['relation'], '已匹配首考及历次补考')
        self.assertEqual([a['activity_id'] for a in g['attempts']], ['first', 'r1', 'r2'])
        self.assertEqual([[u['userId'] for u in a['pending']] for a in g['attempts']], [['u1', 'u2'], ['u2'], ['u2']])
        self.assertEqual(g['attempts'][2]['unknown'][0]['userId'], 'u3')
        self.assertIn(('first', 2), calls)
        self.assertFalse(g['attempts'][0]['in_report_week'])
        self.assertTrue(g['attempts'][2]['in_report_week'])

    async def test_future_ending_retakes_seed_report_when_started_last_week(self):
        r = attempt('r', '培训（重考1）', '2026-11-29 16:00:01', [('u', False)])
        r['activity'].update(startTime='2026-11-29 16:10:00', endTime='2026-12-06 16:10:00')
        for seeds, outside in (([r], []), ([], [r])):
            h, calls = await self.gather_history([r], seeds, outside=outside)
            self.assertEqual(len(h['groups']), 1)
            self.assertEqual(calls, [('r', 1)])

    async def test_multiple_seeds_do_not_duplicate_chain_or_fetch(self):
        rows = [attempt('1', '培训（重考1）', '2026-11-23 08:00:00', [('u', False)]),
                attempt('2', '培训（重考2）', '2026-11-25 08:00:00', [('u', True)])]
        h, calls = await self.gather_history(rows, rows)
        self.assertEqual(len(h['groups']), 1)
        self.assertEqual(len(h['groups'][0]['attempts']), 2)
        self.assertIn('未找到', h['groups'][0]['relation'])
        self.assertEqual(len(calls), 2)

    async def test_multiple_originals_mark_uncertain_and_invalid_omitted(self):
        rows = [attempt('1', '培训', '2026-11-02 08:00:00', [('u', False)]),
                attempt('2', '培训', '2026-11-09 08:00:00', [('u', False)]),
                attempt('3', '培训（重考1）', '2026-11-23 08:00:00', [('u', False)])]
        h, _ = await self.gather_history(rows, [rows[2]])
        self.assertIn('多个同名首考', h['groups'][0]['relation'])
        h, _ = await self.gather_history(rows, [rows[2]], invalid=('3',))
        self.assertEqual(h['groups'], [])
        self.assertEqual(len(h['excluded_activities']), 1)

    async def test_no_last_week_retakes_no_history_requests(self):
        rows = [attempt('1', '培训', '2026-11-23 08:00:00', [('u', False)])]
        h, calls = await self.gather_history(rows, rows)
        self.assertEqual((h['groups'], calls), ([], []))

    async def test_tracking_table_separates_departments_watch_state_and_rounds(self):
        rows = [attempt('first', '培训（46周）', '2026-11-09 08:00:00', [('a', False), ('b', False), ('c', None)]),
                attempt('r1', '培训（46周）（重考1）', '2026-11-16 08:00:00', [('a', False)]),
                attempt('r2', '培训（46周）（重考2）', '2026-11-23 08:00:00', [('b', False)])]
        rows[0]['users'][0].update(name='未看人员', studyNum=0, studyTime=0, firstStudyTime=None)
        rows[0]['users'][1].update(name='观看未合格', studyNum=1, studyTime=2, deptName='部门B')
        rows[0]['users'][2].update(name='未知人员')
        rows[1]['users'][0].update(name='第一次未合格')
        rows[2]['users'][0].update(name='第二次未合格', deptName='部门B')
        h, _ = await self.gather_history(rows, [rows[2]])
        t = tracking_table(h)
        self.assertEqual(t['rounds'], [1, 2])
        a, b = t['rows']
        self.assertEqual(a['unwatched'], '未看人员')
        self.assertEqual(a['unqualified'], '未知人员（状态待核对）')
        self.assertEqual(b['unqualified'], '观看未合格')
        self.assertEqual(a['retakes'][1]['unqualified'], '第一次未合格')
        self.assertEqual(a['retakes'][2]['unqualified'], '—')
        self.assertEqual(b['retakes'][2]['unqualified'], '第二次未合格')
        self.assertEqual(b['retakes'][2]['start'], rows[2]['activity']['startTime'])

    async def test_missing_first_and_round_number_not_renumbered(self):
        r = attempt('r2', '培训（重考2）', '2026-11-23 08:00:00', [('a', False)])
        h, _ = await self.gather_history([r], [r])
        t = tracking_table(h)
        self.assertEqual(t['rounds'], [2])
        self.assertEqual(t['rows'][0]['start'], '待确认')
        self.assertIn('关联待确认', t['rows'][0]['training'])

    async def test_completed_first_not_rewritten_from_incomplete_retake(self):
        rows = [attempt('first', '培训', '2026-11-16 08:00:00', [('a', True)]),
                attempt('retake', '培训（重考1）', '2026-11-23 08:00:00', [('a', False), ('b', False)])]
        h, _ = await self.gather_history(rows, [rows[1]])
        t = tracking_table(h)
        self.assertEqual(t['rows'][0]['unqualified'], '—')
        self.assertIn('首考当前已完成，待核', t['rows'][0]['retakes'][1]['unqualified'])
        self.assertIn('首考无此人员，待核', t['rows'][0]['retakes'][1]['unqualified'])
        self.assertEqual(h['groups'][0]['attempts'][0]['pending'], [])

    async def test_each_group_uses_its_own_seed_dates(self):
        rows = [attempt('a', '甲培训', '2026-11-23 08:00:00', [('u', True)]),
                attempt('ar', '甲培训（重考1）', '2026-11-24 08:00:00', [('u', False)]),
                attempt('b', '乙培训', '2026-11-01 08:00:00', [('u', True)]),
                attempt('br', '乙培训（重考1）', '2026-11-23 08:00:00', [('u', False)])]
        h, _ = await self.gather_history(rows, [rows[1], rows[3]])
        self.assertTrue(all(g['relation'] == '已匹配首考及历次补考' for g in h['groups']))

    async def test_unresolved_requires_two_consecutive_failures(self):
        rows = [attempt('f', '培训', '2026-11-09 08:00:00', [('a', False), ('b', True), ('c', False), ('d', False)]),
                attempt('r1', '培训（重考1）', '2026-11-16 08:00:00', [('a', False), ('b', False), ('c', None), ('d', False), ('new', False)]),
                attempt('r2', '培训（重考2）', '2026-11-23 08:00:00', [('a', False), ('b', False), ('c', False), ('d', True), ('new', False)])]
        h, _ = await self.gather_history(rows, [rows[2]])
        filtered = unresolved_history(h)
        self.assertEqual(filtered['groups'][0]['unresolved_user_ids'], ['a', 'b', 'new'])
        self.assertEqual(len(filtered['groups'][0]['attempts']), 3)
        self.assertTrue(all(set(u['userId'] for u in r['users']) <= {'a','b','new'} for r in filtered['records']))
        self.assertEqual(len(h['records'][0]['users']), 4)  # raw history is preserved
        rows[2]['activity']['name'] = '培训（重考3）'
        h, _ = await self.gather_history(rows, [rows[2]])
        self.assertEqual(unresolved_history(h)['groups'], [])

    async def test_later_third_retake_includes_new_joiner_after_three_failures(self):
        rows = [attempt('f', '培训', '2026-11-02 08:00:00', [('original', True)])]
        for n, date in enumerate(('2026-11-09', '2026-11-16', '2026-11-23'), 1):
            rows.append(attempt(f'r{n}', f'培训（重考{n}）', date+' 08:00:00', [('original', False), ('new', False)]))
        h, _ = await self.gather_history(rows, [rows[-1]])
        result = unresolved_history(h)
        self.assertEqual(result['groups'][0]['unresolved_user_ids'], ['new', 'original'])
        self.assertEqual(len(result['groups'][0]['attempts']), 4)

    async def test_two_failures_include_first_retake_but_pass_or_missing_breaks_streak(self):
        rows=[attempt('f','培训','2026-11-16 08:00:00',[('a',False),('b',True)]),
              attempt('r1','培训（补考1）','2026-11-23 08:00:00',[('a',False),('b',False),('new',False)])]
        h,_=await self.gather_history(rows,[rows[-1]])
        self.assertEqual(unresolved_history(h)['groups'][0]['unresolved_user_ids'], ['a'])
        rows[-1]['users'][0]['isCompletion']=True
        h,_=await self.gather_history(rows,[rows[-1]])
        self.assertEqual(unresolved_history(h)['groups'], [])

    async def test_ongoing_retake_is_not_a_second_failure(self):
        rows=[attempt('f','培训','2026-11-16 08:00:00',[('a',False)]),attempt('r1','培训（补考1）','2026-11-23 08:00:00',[('a',False)])]
        rows[0]['activity']['endTime']='2026-11-22 23:59:59'
        rows[1]['activity']['endTime']='2026-12-06 23:59:59'
        h,_=await self.gather_history(rows,[rows[1]])
        h['snapshot_at']='2026-12-04T18:00:00+08:00'
        self.assertEqual(unresolved_history(h)['groups'],[])

    def test_monday_six_schedule_in_shanghai(self):
        from service.scheduled_task.training_report import CRON
        from service.scheduled_task.repository import compute_next_run
        from models.scheduled_task import ScheduleType
        from service.query.training.summary import TZ
        self.assertEqual(CRON, '0 6 * * 1')
        next_run = compute_next_run(ScheduleType.CRON, datetime(2026, 12, 1, tzinfo=timezone.utc), None, None, CRON)
        self.assertEqual(next_run.astimezone(TZ).isoformat(), '2026-12-07T06:00:00+08:00')
