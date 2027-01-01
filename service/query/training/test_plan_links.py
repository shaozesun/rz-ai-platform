import unittest
from datetime import datetime
from unittest.mock import AsyncMock

from .client import TrainingError
from .plan_links import load_links, reconcile, plan_tables, slot_reason
from .summary import TZ


class LinksTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.start = datetime(2026,11,1,tzinfo=TZ)
        self.end = datetime(2026,12,1,tzinfo=TZ)
        self.slots = [dict(id='21', startTime='2026-11-30 00:00:01', isLink=False)]
        self.project = dict(id='11', projectName='其他培训', yearPlanTableTimeVos=self.slots)
        self.dept = dict(name='部门', category_id='3', annual=dict(items=[self.project]), ids=['42'])
        self.plan = dict(id='42',name='防冻专项',startTime='2026-11-30 00:00:00')
        self.rows = {'42':dict(activity=self.plan,users=[dict(userId='u')])}

    def result(self):
        return reconcile([self.dept],self.rows,self.start,self.end)

    async def test_id_beats_name_and_flag(self):
        request = AsyncMock(return_value=dict(id='21',yearPlanTableId='11',isLink=False,
                            yearPlanTableTimeLinks=[dict(yearPlanTableTimeId='21',planId='42')]))
        await load_links([self.dept],{'42':self.plan},self.rows,self.start,self.end,request)
        self.assertEqual(self.result()['matched'],1)
        self.assertEqual(self.result()['slots'][0]['status'],'按期')

    def test_same_week_name_does_not_create_feedback(self):
        self.plan['name'] = '其他培训'
        self.slots[0].update(activity_ids=[],link_count=0)
        result = self.result()
        self.assertEqual(result['matched'],1)
        self.assertEqual(result['details'][0]['match_basis'],'name_week')
        self.assertEqual(result['details'][0]['plan_ids'],[])
        self.assertEqual(result['slots'][0]['status'],'同名待核实')
        self.plan['startTime']='2026-11-23 00:00:00'
        self.assertEqual(self.result()['unconfirmed'],1)
        self.plan['name']='无关课程'
        self.assertEqual(self.result()['unconfirmed'],1)

    def test_other_department_cannot_supply_missing_week(self):
        self.plan['name'] = '其他培训'
        self.slots[0].update(activity_ids=[], startTime='2026-11-23 00:00:00')
        other = dict(name='另一部门',category_id='4',ids=[],annual=dict(items=[
            dict(id='12',projectName='其他培训',yearPlanTableTimeVos=[
                dict(id='22',startTime='2026-11-30 00:00:00',activity_ids=[])])]))
        result = reconcile([self.dept,other],self.rows,self.start,self.end)
        self.assertEqual(result['unconfirmed'],1)
        self.assertEqual(result['details'][0]['candidate_weeks'],['2026-W48'])

    def test_multiple_same_week_and_conflict(self):
        self.slots[0]['activity_ids'] = ['42']
        self.slots.append(dict(self.slots[0], id='22'))
        t = self.result()
        self.assertEqual((t['matched'],len(t['slots'])),(1,1))
        self.slots[1]['startTime']='2026-11-23 00:00:00'
        result=self.result()
        self.assertEqual(result['matched'],1)
        self.assertEqual(result['details'][0]['match_basis'],'multiple_weeks')
        self.assertEqual([s['status'] for s in result['slots']],['延迟','按期'])
        self.plan['startTime']='2026-11-16 00:00:00'
        self.assertEqual(self.result()['unconfirmed'],1)
        self.assertEqual(self.result()['mismatched'],0)

    def test_next_month_same_week(self):
        self.plan['startTime']='2026-12-01 10:00:00'
        self.slots[0]['activity_ids']=['42']
        t = self.result()
        self.assertEqual(t['total'],0)
        self.assertEqual(t['slots'][0]['status'],'按期')
        self.assertNotIn('待确认',plan_tables([],t['slots'])[0])

    def test_exclusions(self):
        self.slots[0].update(activity_ids=['42'],retake_ids=['42'])
        self.plan['name']='补考'
        self.assertEqual(self.result()['slots'][0]['status'],'仅补考')
        self.slots[0]['retake_ids']=[]
        self.plan['name']='首考'
        self.rows['42']['users']=[]
        self.assertEqual(self.result()['slots'][0]['status'],'学员缺失')
        self.assertEqual(self.result()['total'],0)

    async def test_expands_beyond_nearby_weeks(self):
        self.slots.append(dict(id='22',startTime='2026-03-02 00:00:00'))
        async def request(path, params):
            tid=path.split('/')[-1]
            links=[] if tid=='21' else [dict(yearPlanTableTimeId=tid,planId='42')]
            return dict(id=tid, yearPlanTableId='11', yearPlanTableTimeLinks=links)
        await load_links([self.dept],{'42':self.plan},self.rows,self.start,self.end,request)
        self.assertEqual(self.result()['details'][0]['direction'],'延迟')

    async def test_wrong_detail_aborts(self):
        with self.assertRaises(TrainingError):
            await load_links([self.dept],{},self.rows,self.start,self.end,
                             AsyncMock(return_value=dict(id='99',yearPlanTableId='11',yearPlanTableTimeLinks=[])))

    async def test_onboarding_requires_department_and_linked_project(self):
        from .summary import ONBOARDING_CATEGORY, release_label
        self.plan['name'] = '第二批补考-11.20新员工入职培训'
        self.project['projectName'] = '新员工入职培训'
        request = AsyncMock(return_value=dict(id='21',yearPlanTableId='11',
                            yearPlanTableTimeLinks=[dict(yearPlanTableTimeId='21',planId='42')]))
        await load_links([self.dept],{'42':self.plan},self.rows,self.start,self.end,request)
        self.assertEqual(self.result()['total'],0)
        self.dept['category_id'] = ONBOARDING_CATEGORY
        await load_links([self.dept],{'42':self.plan},self.rows,self.start,self.end,request)
        self.assertEqual(self.result()['matched'],1)
        self.assertEqual(self.result()['slots'][0]['status'],'按期')
        for name in ['补考 2-11.20','补考3-11.20','重考10']:
            self.assertEqual(release_label(dict(self.plan,name=name)), '补考')
        for name in ['第一批补考-11.20','补考-11.20','补考 11.20']:
            self.assertEqual(release_label(dict(self.plan,name=name)), '首考')

    def test_empty_retake_is_not_evidence(self):
        self.slots[0].update(activity_ids=['42'],retake_ids=['42'])
        self.rows['42'].update(users=[],no_learners=True)
        self.assertEqual(self.result()['slots'][0]['status'],'学员缺失')
        heads = plan_tables([],self.result()['slots'])[2]
        self.assertNotIn('空培训', heads)

    def test_customer_projects_only_skip_langfang_operations(self):
        for source, owner in [('信息安全培训','信息安全培训2026年客服部'), ('客户服务培训','客户服务培训2026')]:
            self.project['projectName'] = source
            self.dept.update(category_id='2598589222428345341',ids=[])
            self.assertFalse(self.result()['slots'])
            customer = dict(self.dept, name='廊坊 / 客户服务部', category_id='2594305824700498942',
                            ids=['42'], annual=dict(items=[dict(self.project,projectName=owner,
                            yearPlanTableTimeVos=[dict(self.slots[0],activity_ids=['42'])])]))
            result = reconcile([self.dept,customer],self.rows,self.start,self.end)
            self.assertEqual([(i['project'],i['status']) for i in result['slots']],[(owner,'按期')])
            self.dept.update(category_id='3')
            with self.assertRaises(TrainingError):
                self.result()

    def test_missing_course_and_unpublished(self):
        self.slots[0].update(activity_ids=['42'],isLink=True)
        self.rows['42'].update(users=[],history_unavailable=True,source_message='计划没有包含任何课程')
        missing = self.result()['slots'][0]
        self.assertEqual(missing['status'],'课程缺失')
        self.assertIn('未配置课程',slot_reason(missing,'月'))
        self.slots[0].update(activity_ids=[])
        self.assertEqual(self.result()['slots'][0]['status'],'已反馈待核实')
        self.slots[0].update(isLink=False)
        absent = self.result()['slots'][0]
        self.assertEqual(absent['status'],'未发布')
        self.assertIn('应于第49周发布',slot_reason(absent,'月'))
        self.assertIn('截至本周末未发布培训',slot_reason(absent,'周'))
        self.assertEqual(plan_tables([], [missing,absent])[2],['计划项数','按期','时间偏差','课程缺失','未发布','按期率'])
        self.dept['listed']=[dict(id='56',name='其他培训',createdAt='2026-11-28 00:00:00')]
        self.assertEqual(self.result()['slots'][0]['status'],'同名待核实')
