import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config.settings import settings

from .analysis_render import render_pdf
from .monthly_render import render_month
from .report_review import PeriodReview, first_people, hidden_names, review_group
from .test_analysis import row, snapshot
from .test_monthly import record, report


class PeriodReviewTest(unittest.TestCase):
    def test_shared_display_policy_preserves_original_rows(self):
        with patch.object(settings, 'TRAINING_ROSTER_HIDDEN_NAMES', '甲， 乙'), \
                patch.object(settings, 'TRAINING_YEARLY_HIDDEN_NAMES', '丙'):
            rows = [['甲'], ['乙 '], ['丙'], ['丁']]
            g = review_group('测试', '人', '', ['姓名'], rows, hidden_names())
            self.assertEqual(g['rows'], [['丁']])
            self.assertEqual(g['total'], len(rows))
            self.assertEqual(len(rows), 4)

    def test_first_failures_ignore_retries_and_do_not_merge_names(self):
        r = dict(name='学员', dept='园区', user_id='1', type='首考', watch_status='未观看')
        people = first_people([r, dict(r, type='补考'), dict(r, user_id='2'), dict(r, watch_status='已观看')])
        self.assertEqual([(i['fail'], i['absent']) for i in people], [(2,1),(1,1)])

    def test_month_retains_initial_failures_for_recovered_learners(self):
        data = report(record('a','2026-11-01'), record('b','2026-11-06','水泵维护培训补考1',True),
                      record('c','2026-11-27',uid='2'), record('d','2026-11-30',finish='2026-12-05'))
        self.assertEqual([r['follow_up'] for r in data['first_failures']], ['已安排','观察期未满'])
        self.assertEqual([r['user_id'] for r in data['outstanding']], ['2'])

    def test_limit_applies_to_visible_rows(self):
        r = PeriodReview('Helvetica', 510)
        r.hidden = {'excluded'}
        rows = [['excluded']] + [[str(i)] for i in range(50)]
        r.detail('small','test','people',['姓名'],rows,[1])
        self.assertFalse(r.groups)
        r.detail('large','test','people',['姓名'],rows + [['last']],[1])
        self.assertEqual(len(r.groups['large']['rows']), 51)
        self.assertEqual(r.groups['large']['total'], 52)

    @unittest.skipUnless(Path(settings.RZ_CJK_FONT).is_file(), 'No local CJK font')
    def test_week_and_month_render_filtered_dialog_and_toc(self):
        item = row('a', '课程', [(str(i), False) for i in range(53)])
        for i, u in enumerate(item['users']):
            u.update(name=f'学员{i}', studyTime=0, studyNum=0)
        with TemporaryDirectory() as folder, patch.object(settings,'TRAINING_ROSTER_HIDDEN_NAMES','学员0,学员1'):
            target = Path(folder) / 'review.json'
            for render, data, args in [(render_pdf,snapshot([item]),('全国',)), (render_month,report(item),())]:
                nav = render(data, Path(folder)/'test.pdf', settings.RZ_CJK_FONT, *args, review_target=target)
                self.assertEqual((nav[0]['anchor'],nav[0]['page']), ('executive-summary',2))
                groups = json.loads(target.read_text())
                for key in ('unseen','pending'):
                    self.assertEqual(len(groups[key]['rows']),51)
                    self.assertEqual(groups[key]['total'],53)
                    self.assertFalse({'学员0','学员1'} & {r[1] for r in groups[key]['rows']})
                    self.assertTrue(any(n['anchor']=='attachment-'+key for n in nav))
