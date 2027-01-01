import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from .test_monthly import record
from .test_yearly import report
from .yearly_render import render_year
from .yearly_review import review_groups


class YearReviewTest(unittest.TestCase):
    def test_distinct_people_and_recovery(self):
        data = report(record('a', '2026-01-02'), record('b', '2026-01-08', '水泵维护培训补考1', True),
                      record('c', '2026-02-10'), record('d', '2026-02-11', passed=None, uid='2'))
        tables = review_groups(data, set())
        for key, count in [('unseen', 2), ('repeat', 2), ('pending', 1)]:
            self.assertEqual(len(tables[key]['rows']), 1)
            self.assertEqual(tables[key]['rows'][0][-1], count)

    def test_missing_learner_and_no_retake_are_separate(self):
        data = report(record('a', '2026-01-02'), record('b', '2026-01-08', '水泵维护培训补考1', uid='2'),
                      record('c', '2026-03-02', '安全培训'))
        rows = review_groups(data, set())['followup']['rows']
        self.assertCountEqual([(r[1], r[2], r[5]) for r in rows],
                              [('学员','水泵维护培训','名单未见本人'), ('学员','安全培训','未查到安排')])
        for row in data['tracked']:
            row.pop('activity_id')
        self.assertTrue(all(r[2] == '未留存' for r in review_groups(data, set())['followup']['rows']))

    def test_only_confirmed_week_differences_and_strict_aging(self):
        data = report(record('a', '2026-02-02'), record('b', '2026-03-01','无关联培训'))
        data['issues'] = [dict(site='惠州', department='A1分部', name='甲', course='测试', count=2,
                               last='2026-08-02', days=d, status='未查到安排') for d in (90,91)]
        groups = review_groups(data, {'a'})
        self.assertEqual([row[-1] for row in groups['schedule']['rows']], ['a'])
        self.assertIn('核对', groups['schedule']['rows'][0][-2])
        self.assertEqual([row[-2] for row in groups['overdue']['rows']], [91])

    def test_attachment_threshold_and_dialog_counts(self):
        from config.settings import settings
        if not Path(settings.RZ_CJK_FONT).is_file():
            self.skipTest('No local CJK font')
        item = record('a', '2026-01-02')
        item['users'] = [dict(item['users'][0], userId=str(i), studyNum=int(i == 50)) for i in range(51)]
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'review.json'
            nav = render_year(report(item), Path(tmp) / 'test.pdf', settings.RZ_CJK_FONT, review_target=out)
            groups = json.loads(out.read_text())
            self.assertEqual(set(groups), {'pending', 'followup'})
            self.assertEqual(len(review_groups(report(item), set())['unseen']['rows']), 50)
            self.assertEqual(len(groups['pending']['rows']), 51)
            self.assertEqual([n['anchor'] for n in nav if n['anchor'].startswith('attachment-')],
                             ['attachment-pending','attachment-followup'])

    def test_display_exclusion_keeps_totals_and_source(self):
        data = report(record('a', '2026-01-02'), record('b', '2026-02-01'))
        original = json.dumps(data, ensure_ascii=False)
        groups = review_groups(data, set(), hidden_names={'学员'})
        for key in ('pending', 'repeat', 'unseen', 'followup'):
            self.assertGreater(groups[key]['total'], 0)
            self.assertEqual(groups[key]['rows'], [])
        self.assertEqual(json.dumps(data, ensure_ascii=False), original)

    def test_small_groups_are_inline_without_dialog(self):
        from config.settings import settings
        if not Path(settings.RZ_CJK_FONT).is_file():
            self.skipTest('No local CJK font')
        data = report(record('a', '2026-03-02'))
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'review.json'
            out.write_text('stale')
            nav = render_year(data, Path(tmp) / 'test.pdf', settings.RZ_CJK_FONT, review_target=out)
            self.assertFalse(out.exists())
            self.assertFalse(any(n['anchor'].startswith(('attachment-', 'delay-appendix')) for n in nav))
