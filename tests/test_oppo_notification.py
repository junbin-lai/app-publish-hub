import unittest
from unittest.mock import Mock, patch

from app_store import feishu_bot as bot
from app_store.share_image import _build_rows


class OppoNotificationTests(unittest.TestCase):
    def setUp(self):
        self.task = dict(app_id='demo', version_code=2, version_name='2.0')
        self.old = dict(platform='oppo', current_version_code=1, state='published', live_version_names=['1.0'])
        self.rows = [dict(platform='apple', state='published'), self.old]
        self.now = 0
        clock = patch.object(bot, 'time')
        fake = clock.start()
        self.addCleanup(clock.stop)
        fake.monotonic.side_effect = lambda: self.now
        fake.sleep.side_effect = self.advance

    def advance(self, seconds):
        self.assertEqual(seconds, 10)
        self.now += seconds

    def test_old_version_timeout(self):
        query = Mock(return_value=([self.old], []))
        bot._wait_for_oppo_status(query, self.task, self.rows)
        self.assertEqual(self.now, 60)
        self.assertEqual(query.call_count, 5)
        row = _build_rows(self.rows)[1]
        self.assertEqual(row['badge'][0], '已提交')
        self.assertEqual(row['lines'], [('已上架', '1.0'), ('', '状态同步中')])
        self.assertEqual(self.old['state'], 'published')
        self.assertEqual(self.rows[0]['state'], 'published')

    def test_new_version_with_stale_badge_waits(self):
        stale = dict(self.old, current_version_code=2, live_version_names=['2.0'])
        result = dict(platform='oppo', current_version_code=2, state='reviewing')
        query = Mock(side_effect=[([stale], []), ([result], [])])
        bot._wait_for_oppo_status(query, self.task, self.rows)
        self.assertEqual(self.now, 20)
        self.assertEqual(self.rows[1], result)
        query.assert_called_with('demo', 'oppo')

    def test_errors_without_initial_oppo_row(self):
        self.rows.pop()
        query = Mock(return_value=([], [{'platform': 'oppo', 'error': 'timeout'}]))
        bot._wait_for_oppo_status(query, self.task, self.rows)
        self.assertEqual(self.now, 60)
        self.assertEqual(self.rows[1]['audit_note'], '状态待确认')
        self.assertEqual(self.rows[1]['platform'], 'oppo')

    def test_confirmed_first_result_skips_wait(self):
        for state in ('reviewing', 'pending', 'rejected'):
            self.rows[1] = dict(platform='oppo', current_version_code=2, state=state)
            query = Mock()
            bot._wait_for_oppo_status(query, self.task, self.rows)
            query.assert_not_called()
            self.assertEqual(self.rows[1]['state'], state)
            self.assertEqual(self.now, 0)
