import unittest
from datetime import datetime

from .monthly import build_month, shift, TZ


END = datetime(2026, 12, 1, tzinfo=TZ)


def record(aid, day, title='水泵维护培训', passed=False, finish=None, uid='1'):
    return dict(activity=dict(id=aid, name=title, startTime=day+' 09:00:00',
                              endTime=(finish or day)+' 18:00:00'),
                users=[dict(userId=uid, name='学员', isCompletion=passed, studyTime=0, studyNum=0)])


def report(*records):
    rows = {r['activity']['id']: r for r in records}
    annual = dict(items=[dict(id='a', projectName='水泵维护培训',
                  yearPlanTableTimeVos=[dict(id='10',startTime='2026-11-02 00:00:00',activity_ids=list(rows))])])
    return build_month(END, [dict(name='测试', category_id='1', park='园区', annual=annual, ids=list(rows))], rows)


class MonthTest(unittest.TestCase):
    def test_issue_park_follows_participant_not_publisher(self):
        from .monthly_render import issue_department
        base = dict(park='廊坊', department='A2分部', course='HZA2+A3-配置管理流程')
        self.assertEqual(issue_department(base), '地区待核实/A2分部')
        self.assertEqual(issue_department(dict(base, personnel_park='佛山')), '佛山/A2分部')
        self.assertEqual(issue_department(dict(base, department='重庆/A2分部A组')), '重庆/A2分部')
        self.assertEqual(issue_department(dict(base, course='入职培训')), '地区待核实/A2分部')

    def test_issue_location_never_uses_other_course_titles(self):
        from .monthly_render import issue_department
        records = [record('1','2026-11-01','PHD2-安全培训',True),
                   record('2','2026-11-02','CQA2-安全培训',True,uid='2'),
                   record('3','2026-11-03'), record('4','2026-11-12','水泵维护培训补考1')]
        for r in records:
            r['users'][0]['deptName'] = 'D2分部智能化组'
        self.assertEqual(issue_department(report(*records)['issues'][0]), '地区待核实/D2分部')

    def test_first_exam_metrics_exclude_unknown(self):
        from collections import Counter
        from .monthly_render import first_exam_metrics
        data = first_exam_metrics(Counter(fn=10000, fp=9919, fu=1, fa=68, final=9967))
        self.assertEqual((data['absent'], data['other'], data['total']), (68, 12, 80))
        self.assertEqual((data['recovered'], data['remaining'], data['rate']), (48, 32, .6))
        self.assertIsNone(first_exam_metrics(Counter())['total'])
        self.assertIsNone(first_exam_metrics(Counter(fn=10, fp=10, final=10))['rate'])

    def test_follow_up_checks_same_round_and_user(self):
        first = record('1','2026-11-01')
        retry = record('2','2026-11-08','水泵维护培训补考1')
        other = record('3','2026-11-09','其他培训补考2')
        def result(*records):
            return report(first,retry,*records)['issues'][0]['follow_up']
        self.assertEqual(result(other),'未查到安排')
        other['activity']['name']='水泵维护培训补考2'
        other['users'][0]['userId']='another'
        self.assertEqual(result(other),'名单未见本人')
        other['users'][0]['userId']='1'
        other['activity']['endTime']='2026-12-01 00:00:00'
        self.assertEqual(result(other),'已安排')
        other['activity']['createdAt']='2026-12-01 09:00:00'
        self.assertEqual(result(other),'未查到安排')

    def test_follow_up_requires_full_next_week(self):
        from .monthly import follow_up
        last = datetime(2026,11,22,18,tzinfo=TZ)
        self.assertEqual(follow_up(last,'1',[],END),'未查到安排')
        self.assertEqual(follow_up(last.replace(day=23),'1',[],END),'观察期未满')
        self.assertEqual(follow_up(last,'1',[(last.replace(day=30).date(),{'1'})],END),'未查到安排')

    def test_period(self):
        self.assertEqual(shift(datetime(2027,1,31,9,tzinfo=TZ), -1), END)
        from service.scheduled_task.report_templates import preset_meta
        from service.scheduled_task.training_report import MONTH_KEY
        meta = preset_meta(MONTH_KEY)
        self.assertEqual((meta['period'], meta['cron']), ('monthly','0 7 1 * *'))

    def test_month_boundary(self):
        empty = dict(record('4','2026-11-01'), users=[], no_learners=True)
        data = report(record('1','2026-11-30',finish='2026-12-01'),
                      record('2','2026-11-03'), record('3','2026-12-01'), empty)
        c = data['stats']['2026-11']['全国']
        self.assertEqual((c['first'], c['open'], c['people'], c['n'], c['absent']), (2,1,1,1,1))
        self.assertEqual(len(data['plans']), 2)

    def test_deadlines_and_distinct_people(self):
        missing = record('3','2026-11-06')
        missing['activity']['endTime'] = None
        data = report(record('1','2026-11-01'), record('2','2026-11-30',finish='2026-12-01'), missing)
        for c in data['stats']['2026-11'].values():
            self.assertEqual((c['people'], c['all'], c['n']), (1, 3, 1))
            self.assertEqual((c['open'], c['missing_end']), (2, 1))

    def test_multiple_batches_cover_one_slot(self):
        data = report(record('1','2026-11-02'), record('2','2026-11-04'))
        self.assertEqual([i['status'] for i in data['slots']], ['按期'])
        self.assertEqual(len(data['plans']),2)

    def test_late_joiner_and_resolution(self):
        data = report(record('1','2026-10-01',uid='2'),
                      record('2','2026-10-08','水泵维护培训重考1'),
                      record('3','2026-10-15','水泵维护培训补考2'),
                      record('4','2026-11-05','水泵维护培训补考3',True))
        c = data['stats']['2026-11']['全国']
        self.assertEqual((c['carry'],c['resolved'],c['pending'],c['final']), (1,1,0,0))
        self.assertEqual(data['stats']['2026-10']['全国']['pending'],1)

    def test_no_double_credit(self):
        data = report(record('1','2026-11-02'),
                      record('2','2026-11-09','水泵维护培训重考1',True),
                      record('3','2026-11-16','水泵维护培训补考2',True))
        c = data['stats']['2026-11']['全国']
        self.assertEqual((c['fn'],c['fp'],c['final'],c['rp']), (1,0,1,2))

    def test_onboarding_follows_user_and_course_set_across_batches(self):
        records = [record('1','2026-11-02','第一批补考-公司文化'),
                   record('2','2026-11-03','第二批补考-公司文化',uid='2'),
                   record('3','2026-11-10','补考 2-文化')]
        for r in records:
            r['activity']['onboarding']=True
            r['statistics_pages']=[dict(courseRecordList=[dict(course=dict(id=k)) for k in [1,2]])]
        data = report(*records)
        self.assertEqual(len(data['issues']),1)
        self.assertEqual(data['stats']['2026-11']['全国']['first'],2)
        records[-1]['statistics_pages'][0]['courseRecordList'].pop()
        self.assertEqual(report(*records)['issues'],[])

    def test_month_end_roster_keeps_all_first_exam_participants(self):
        first = record('1','2026-11-01')
        first['users'].append(record('b','2026-11-01',uid='2')['users'][0])
        passed = record('2','2026-11-08','水泵维护培训补考1',True)
        pending = record('3','2026-11-12','水泵维护培训补考2',uid='2')
        later = record('4','2026-11-30','水泵维护培训补考3',True,finish='2026-12-01',uid='2')
        data = report(first, passed, pending, later)
        self.assertEqual(data['stats']['2026-11']['全国']['final'],1)
        self.assertEqual([(v['user_id'],v['activity_id']) for v in data['outstanding']],[('2','3')])

    def test_monthly_roster_uses_weekly_layout(self):
        from .monthly_render import monthly_personnel_table
        exam = record('1','2026-11-02')
        exam['users'][0].update(name='甲',deptName='A1分部A组')
        exam['users'].append(dict(exam['users'][0],userId='2',name='乙',deptName='A1分部B组'))
        exam['users'].append(dict(exam['users'][0],userId='3',name='丙',studyNum=1))
        retry = record('2','2026-11-09','水泵维护培训补考1',uid='4')
        headers, rows, _ = monthly_personnel_table(report(exam,retry)['outstanding'])
        self.assertEqual(headers,['类型','培训名称','开始时间','结束时间','未观看名单','不合格人员'])
        self.assertEqual([r[0] for r in rows],['首考','补考'])
        self.assertEqual(rows[0][2:4],['2026-11-02 09:00:00','2026-11-02 18:00:00'])
        self.assertEqual(rows[0][4:],[ '（地区待核实/A1分部）\n甲、乙','（地区待核实/A1分部）\n丙'])

    def test_missing_result_is_not_a_failure(self):
        data = report(record('1','2026-11-02',passed=None))
        self.assertEqual(data['outstanding'],[])
        self.assertEqual(data['stats']['2026-11']['全国']['fu'],1)
