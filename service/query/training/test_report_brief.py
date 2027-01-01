import unittest

from .report_brief import plan_focus


class BriefTests(unittest.TestCase):
    def test_no_plans(self):
        self.assertIn('无可核对', plan_focus([]))

    def test_unknown_is_separate(self):
        text = plan_focus([dict(status='符合'), dict(status='待确认')])
        self.assertIn('0 场有时间偏差', text)
        self.assertIn('1 场待确认', text)

    def test_shared_plan(self):
        item = dict(status='不符合', project='课程甲', department='园区甲',
                    planned_weeks=['2026-W52'], published_week='2027-W01')
        text = plan_focus([item, item])
        self.assertIn('2 场关联园区甲', text)
        self.assertIn('2026 年第 52 周', text)
        self.assertIn('2027 年第 1 周', text)
        self.assertNotIn('待确认', text)

    def test_multiple_departments_and_directions(self):
        item = dict(status='不符合', project='课程乙', department='园区乙',
                    published_week='2026-W10', direction='提前')
        text = plan_focus([item, dict(item, department='园区丙', published_week='2026-W12', direction='延迟')])
        self.assertNotIn('园区乙', text)
        self.assertIn('提前 1 场', text)
        self.assertIn('延迟 1 场', text)
