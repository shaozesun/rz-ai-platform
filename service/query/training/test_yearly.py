import unittest
from datetime import datetime
from tempfile import TemporaryDirectory
from pathlib import Path

from .summary import TZ
from .yearly import year_window, select_plans, build_year
from .test_monthly import record

START = datetime(2026,1,1,tzinfo=TZ)
END = datetime(2027,1,1,tzinfo=TZ)


def report(*records, end=END):
    rows={r['activity']['id']:r for r in records}
    annual=dict(items=[dict(id='1', projectName='水泵维护培训',yearPlanTableTimeVos=[
        dict(id='10',startTime='2026-01-01 00:00:00',activity_ids=['a'])])])
    return build_year(START,end,[dict(park='惠州',name='惠州 / A2',category_id='1',annual=annual,ids=list(rows))],rows)


class AnnualTest(unittest.TestCase):
    def test_window_and_preset(self):
        from service.scheduled_task.report_templates import preset_meta
        from service.scheduled_task.training_report import YEAR_KEY
        meta=preset_meta(YEAR_KEY)
        self.assertEqual((meta['period'],meta['cron']),('yearly','0 5 1 1 *'))
        self.assertEqual(year_window(END),(START,END))
        self.assertEqual(year_window(START.replace(month=12,day=28,hour=10),True),
                         (START,START.replace(month=12,day=28)))

    def test_yearly_schedule_and_reporting_period(self):
        from models.scheduled_task import ScheduleType
        from service.scheduled_task.repository import compute_next_run
        from service.scheduled_task.training_report import YEAR_CRON
        before = datetime(2026, 12, 31, 23, tzinfo=TZ)
        trigger = compute_next_run(ScheduleType.CRON, before, None, None, YEAR_CRON)
        self.assertEqual(trigger.astimezone(TZ), END.replace(hour=5))
        self.assertEqual(year_window(trigger), (START, END))
        following = compute_next_run(ScheduleType.CRON, trigger, None, None, YEAR_CRON)
        self.assertEqual(following.astimezone(TZ), END.replace(year=2028, hour=5))

    def test_full_year_cross_month(self):
        d=report(record('a','2026-01-02'),record('b','2026-02-01','水泵维护培训补考1',True),
                 record('c','2026-12-31',finish='2027-01-01'),record('d','2027-01-01'))
        c=d['quality']['全国']
        self.assertEqual((c['fail'],c['recovered'],c['eligible'],c['within']),(1,1,1,1))
        self.assertEqual((d['coverage']['全国']['people'],d['coverage']['全国']['open']),(1,1))
        self.assertEqual(d['plans']['counts']['全国']['按期'],1)
        self.assertEqual(d['plans']['total'],2)

    def test_learner_outcomes_count_each_learner_once(self):
        from .yearly_render import learner_outcomes
        people = [dict(unknown=1), dict(fail=2), dict(fail=3, pending=1),
                  dict(fail=2, pending=2), {'pass': 1}]
        self.assertEqual(learner_outcomes(people),
                         dict(failed=3, recovered=1, pending=2, attempts=3, multiple=1))
        self.assertFalse(learner_outcomes([]))

    def test_learner_outcomes_follow_same_cycle_retake(self):
        from .yearly_render import learner_outcomes
        d = report(record('a', '2026-01-02'), record('b', '2026-02-01', '水泵维护培训补考1', True),
                   record('c', '2026-12-31', finish='2027-01-02', uid='2'))
        self.assertEqual(learner_outcomes(d['personnel']), dict(failed=1, recovered=1))

    def test_rolling_issue_closes_in_new_year(self):
        rows=[record('a','2025-12-01'), record('b','2025-12-09','水泵维护培训补考1'),
              record('c','2026-01-02','水泵维护培训补考2',True)]
        self.assertEqual(len(select_plans([r['activity'] for r in rows],START,END)),3)
        d=report(*rows)
        self.assertEqual((d['flows'][1]['carry'],d['flows'][1]['resolved'],len(d['issues'])),(1,1,0))
        self.assertEqual(d['coverage']['全国']['all'],1)

    def test_late_entrant_and_deadline(self):
        d=report(record('a','2026-12-01',passed=True),
                 record('b','2026-12-22','水泵维护培训补考1',uid='2'),
                 record('c','2026-12-29','水泵维护培训补考2',uid='2'),
                 record('d','2026-12-31','水泵维护培训补考3',True,finish='2027-01-02',uid='2'))
        self.assertEqual(len(d['issues']),1)
        self.assertEqual(d['issues'][0]['status'],'按期安排')
        self.assertEqual(d['quality']['全国']['recovered'],0)

    def test_unknown_and_unobserved(self):
        d=report(record('a','2026-12-29'), record('b','2026-12-29',passed=None,uid='2'))
        c=d['quality']['全国']
        self.assertEqual((c['观察期未满'],c['unknown'],c['eligible']),(1,1,0))

    def test_native_slot_with_different_titles_requires_course_and_learner(self):
        first = record('a','2026-01-02')
        retry = record('b','2026-01-08','更名培训补考1',True)
        for r in (first,retry):
            r['statistics_pages'] = [dict(courseRecordList=[dict(course=dict(id=5))])]
        annual = dict(items=[dict(id='11',projectName='水泵维护培训',yearPlanTableTimeVos=[
            dict(id='21',startTime='2026-01-01 00:00:00',activity_ids=['a','b'],retake_ids=['b'])])])
        dept = dict(park='惠州',name='惠州 / A2',category_id='1',annual=annual,ids=['a','b'])
        def result():
            return build_year(START,END,[dept],{'a':first,'b':retry})
        self.assertEqual(result()['quality']['全国']['recovered'],1)
        retry['users'][0]['userId']='2'
        self.assertEqual(result()['quality']['全国']['recovered'],0)
        retry['users'][0]['userId']='1'
        retry['statistics_pages'][0]['courseRecordList'][0]['course']['id']=6
        self.assertEqual(result()['quality']['全国']['recovered'],0)

    def test_future_creation_and_duplicate_departments(self):
        p = record('a','2026-12-25')
        p['activity']['createdAt']='2026-12-28 09:00:00'
        self.assertEqual(select_plans([p['activity']],START,END.replace(year=2026,month=12,day=28)),[])
        self.assertEqual(report(p,p)['coverage']['全国']['all'],1)

    def test_behavior_groups_count_people_and_only_failed_first_exams(self):
        from .yearly_render import failure_behavior
        first = record('a', '2026-01-01')
        second = record('b', '2026-02-01')
        third = record('c', '2026-03-01')
        for row in (first, second):
            user = row['users'][0]
            row['users'].append(dict(user, userId='2', studyTime=10))
            row['users'].append(dict(user, userId='3', studyNum=int(row is second)))
        third['users'][0].update(studyNum=1)
        rows = report(first, second, third,
                      record('d','2026-04-01','水泵维护培训补考1',uid='2'),
                      record('e','2026-05-01',passed=True,uid='4'),
                      record('f','2026-12-31',finish='2027-01-01',uid='5'))
        groups, repeated = failure_behavior(rows['personnel'])
        self.assertEqual(groups['两种情况均有'], dict(people=2, failures=5, unseen=3))
        self.assertEqual(groups['全部有学习记录']['people'], 1)
        self.assertEqual(groups['全部未观看']['people'], 0)
        self.assertEqual(repeated, dict(people=1, unseen=2))
        self.assertEqual(sum(c['failures'] for c in groups.values()), rows['quality']['全国']['fail'])

    def test_incomplete_study_fields_do_not_prove_participation(self):
        from .yearly_render import failure_behavior
        first = record('a', '2026-01-01')
        first['users'].append(dict(first['users'][0], userId='2', studyTime=None))
        first['users'].append(dict(first['users'][0], userId='3', firstStudyTime='2026-01-01 11:00:00'))
        groups, repeated = failure_behavior(report(first)['personnel'])
        self.assertEqual(groups['全部未观看']['people'], 1)
        self.assertEqual(groups['学习记录不完整']['people'], 1)
        self.assertEqual(groups['全部有学习记录']['people'], 1)
        self.assertFalse(repeated)

    def test_empty_report(self):
        from config.settings import settings
        from .yearly_render import render_year
        if not Path(settings.RZ_CJK_FONT).is_file():
            self.skipTest('No local CJK font')
        with TemporaryDirectory() as folder:
            nav = render_year(report(),Path(folder)/'test.pdf',settings.RZ_CJK_FONT)
            chapters = [entry for entry in nav if entry['level'] == 0]
            titles = [entry['title'] for entry in nav]
            self.assertIn('未通过人员行为特征', titles)
            self.assertNotIn('重复未通过人员', titles)
            self.assertLess(titles.index('07 遗留问题追踪'), titles.index('期末遗留人员与培训'))
            self.assertEqual(len(chapters),8)
            self.assertEqual(chapters[0]['page'],2)
            self.assertIn('执行摘要',chapters[0]['title'])
            self.assertEqual(nav[1]['page'],3)
            self.assertEqual(len({entry['anchor'] for entry in nav}),len(nav))

    def test_executive_findings_use_only_long_open_issues_and_repeat_absences(self):
        from collections import Counter
        from .yearly_render import executive_findings
        rows = executive_findings(Counter(),Counter(fail=5,absent=3),[
            dict(status='未查到安排',days=91),dict(status='未查到安排',days=90),
            dict(status='名单未见本人',days=95)], [dict(absent=1),dict(absent=2)])
        self.assertIn('1 项未查到后续补考安排',rows[0][1])
        self.assertIn('1 项有同轮补考',rows[0][1])
        self.assertIn('1 人至少两次未观看',rows[1][1])
        self.assertIn('60.00%',rows[1][1])

    def test_recovery_independent_of_scheduling_evidence(self):
        from .yearly_render import recovery_by_status
        results = recovery_by_status([
            dict(status='按期安排', days=None),
            dict(status='按期安排', days=0),
            dict(status='未查到安排', days=7),
        ])
        self.assertEqual(results['按期安排']['total'], 2)
        self.assertEqual(results['按期安排']['passed'], 1)
        self.assertEqual(results['未查到安排']['passed'], 1)
        self.assertFalse(recovery_by_status([]))

    def test_delay_review_keeps_each_exam_and_separates_departments(self):
        from .yearly_render import delay_review
        source = dict(department='园区 / 运维部',project='制度培训',planned_weeks=['2026-W15'],
                      published_week='2026-W42',gap=27,training_name='制度培训',creator='甲')
        plans = dict(slots=[dict(department=source['department'],project='制度培训',week='2026-W42')],
                     details=[dict(source,activity_id='1'),dict(source,activity_id='2',creator='乙'),
                              dict(source,activity_id='3',department='其他园区'),
                              dict(source,activity_id='4',project='另一课程'),
                              dict(source,activity_id='5',gap=2,planned_weeks=['2026-W40']),
                              dict(source,activity_id='6',gap=3,planned_weeks=['2026-W39'])])
        late,batches,review,flagged = delay_review(plans)
        self.assertEqual(len(late),5)
        self.assertEqual(sum(sum(c.values()) for c in batches.values()),5)
        self.assertEqual(batches[source['department'],'2026-W15','2026-W42'],{'甲':2,'乙':1})
        self.assertEqual(flagged,{'1','2','6'})
        self.assertEqual(sum(review.values()),3)
        self.assertEqual(source['planned_weeks'],['2026-W15'])
