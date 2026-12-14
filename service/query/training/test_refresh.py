import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from service.scheduled_task import training_report as report
from .summary import TZ


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_unchanged_version_skips_collection(self):
        await self.check_refresh('same', False)

    async def test_changed_or_legacy_version_collects_and_keeps_old_report_on_failure(self):
        for version in ('old', None):
            await self.check_refresh(version, True)

    async def check_refresh(self, version, should_collect):
        existing = dict(run_id='run', thread_id='thread', status='success', training_revision=version)
        collection = SimpleNamespace(find_one=AsyncMock(return_value=existing), update_one=AsyncMock())
        manager = MagicMock()
        manager.db.__getitem__.return_value = collection
        collect = AsyncMock(side_effect=RuntimeError('upstream unavailable'))
        finish = AsyncMock()
        with patch.object(report, 'mongodb_manager', manager), patch.object(report, 'LeaderLock') as lock, \
             patch.object(report, 'training_revision', return_value='same'), \
             patch.object(report.repo, 'get_run', AsyncMock(return_value=SimpleNamespace(run_id='run'))), \
             patch.object(report.repo, 'finish_run', finish), \
             patch('service.query.training.park.collect_park', collect), \
             patch.object(report.settings, 'TRAINING_DEPARTMENTS_FILE', 'scope.json'):
            lock.return_value.try_acquire.return_value = True
            args = dict(now=datetime(2026, 12, 14, tzinfo=TZ), refresh_if_changed=True)
            if should_collect:
                with self.assertRaises(RuntimeError):
                    await report.run_training_task(SimpleNamespace(template_id=report.KEY, task_id='task'), **args)
                collection.update_one.assert_awaited_once()
                self.assertEqual(collection.update_one.call_args.args[1]['$set']['status'], 'success')
            else:
                result = await report.run_training_task(SimpleNamespace(template_id=report.KEY, task_id='task'), **args)
                self.assertEqual(result, 'run')
            self.assertEqual(collect.await_count, int(should_collect))
            finish.assert_not_awaited()
            lock.return_value.release.assert_called_once()
