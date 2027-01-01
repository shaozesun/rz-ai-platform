import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from datetime import datetime
from .summary import TZ, list_plans
from .plan_timing import fetch_plans
from .park import collect_park


class ParkTests(unittest.IsolatedAsyncioTestCase):
    def test_national_scope_has_five_parks_and_distinct_paired_categories(self):
        from urllib.parse import urlsplit, parse_qs
        scopes=json.loads(Path('config/training/nationwide.json').read_text())
        self.assertEqual({r['park'] for r in scopes}, {'廊坊','平湖','惠州','佛山','重庆'})
        self.assertEqual(len({r['category_id'] for r in scopes}), 36)
        for r in scopes:
            self.assertEqual(parse_qs(urlsplit(r['annual_url']).query)['categoryId'][0], r['category_id'])
            self.assertEqual(parse_qs(urlsplit(r['activities_url']).query)['categoryIds'][0], r['category_id'])

    async def test_missing_course_is_not_a_completed_or_failed_person(self):
        from .client import TrainingNoCourses, TrainingError
        from .summary import collect_details, collect
        p=dict(id='missing',createdAt='2026-11-23 10:00:00',startTime='2026-11-23 10:00:00',endTime='2026-11-29 10:00:00')
        request=AsyncMock(side_effect=TrainingNoCourses('计划没有包含任何课程'))
        rows=await collect_details([p],request=request)
        self.assertTrue(rows[0]['history_unavailable'])
        self.assertEqual(rows[0]['users'],[])
        result=await collect('test',datetime(2026,11,23,tzinfo=TZ),datetime(2026,11,30,tzinfo=TZ),plans=[p],request=request)
        self.assertEqual(result['activities'],[])
        self.assertEqual(len(result['excluded_activities']),1)

    async def test_empty_department_zero_page_size(self):
        request = AsyncMock(return_value=dict(page=0,size=0,total=0,yearPlanTableVos=[]))
        self.assertEqual((await fetch_plans('1',[2026],request=request))['items'],[])
        request = AsyncMock(return_value=dict(page=0,size=0,total=0,planVoList=[]))
        self.assertEqual(await list_plans('1',request=request),[])

    async def test_shared_training_counted_once_when_one_linked_week_matches(self):
        start=datetime(2026,11,23,tzinfo=TZ);end=datetime(2026,11,30,tzinfo=TZ)
        activity=dict(id='shared',name='培训主题',createdAt='2026-11-23 10:00:00',startTime='2026-11-23 10:00:00',endTime='2026-11-29 10:00:00')
        async def collect(category,*args,**kwargs):
            return dict(start=start.isoformat(),end_exclusive=end.isoformat(),activities=[dict(activity=dict(activity),users=[dict(userId="u")],no_learners=False)])
        async def annual(category,*args):
            date='2026-11-23' if category=='1' else '2026-11-16'
            return dict(items=[dict(id=category,projectName='培训主题',yearPlanTableTimeVos=[dict(id=category+'0',startTime=date+' 00:00:00')])])
        async def request(path,params):
            if '/time/' not in path:
                return {'total':1}
            rid,_,tid = path.split('/')[-3:]
            return dict(id=tid, yearPlanTableId=rid,
                        yearPlanTableTimeLinks=[dict(yearPlanTableTimeId=tid,planId='shared')])
        scopes=[dict(name=c,category_id=c,annual_url='https://api.ddbes.com/training/backend/v1/year-plan-table/index',activities_url='https://api.ddbes.com/training/backend/v1/plan/index') for c in ('1','2')]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'scopes.json';path.write_text(json.dumps(scopes))
            with patch('service.query.training.park.get',side_effect=request), patch('service.query.training.park.list_plans',AsyncMock(return_value=[activity])),patch('service.query.training.park.collect',side_effect=collect),patch('service.query.training.park.fetch_plans',side_effect=annual),patch('service.query.training.park.collect_history',AsyncMock(return_value={'groups':[]})):
                s=await collect_park(path,start,end,checkpoint_dir=Path(tmp)/'cache')
            self.assertEqual(len(s['activities']),1)
            self.assertEqual(s['activities'][0]['source_departments'],['1','2'])
            self.assertEqual(s['publication_timing']['unconfirmed'],0)
            self.assertEqual(s['publication_timing']['matched'],1)
            self.assertEqual(s['publication_timing']['details'][0]['match_basis'],'multiple_weeks')
