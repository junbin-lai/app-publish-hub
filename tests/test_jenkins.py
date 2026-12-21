"""Offline Jenkins adapter tests. No real credentials or connections."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from app_store import jenkins
from app_store.base import StoreError


def response(body, status=200, **headers):
    r = requests.Response()
    r.status_code = status
    r.headers.update(headers)
    r._content = body
    r._content_consumed = True
    return r


class JenkinsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / 'test.json'
        self.target = Path(tmp.name) / 'empty'
        self.target.touch()
        self.config.write_text(json.dumps(dict(enabled=True, username='tester', api_token='fake',
            base_url='https://example.invalid/ci/', jobs={'demo': {'apk': 'folder/job 1',
            'aab': 'bundle', 'app': '../bad'}, 'other': {'apk': 'folder/job 1'}})))
        env = patch.dict(os.environ, APPSTORE_JENKINS_CONFIG=str(self.config))
        env.start()
        self.addCleanup(env.stop)
        mock = patch('requests.adapters.HTTPAdapter.send')
        self.send = mock.start()
        self.addCleanup(mock.stop)
        self.send.return_value = self.builds()

    def builds(self):
        paths = ['release/foo bar.apk', 'release/foo.aab', '../evil.apk', '/evil.apk',
                 'https://evil.invalid/file.apk', 'dir\\evil.apk', '%2e%2e/evil.apk', 'bad?x.apk']
        builds = [dict(result=result, number=num, timestamp=1234567890000,
                       artifacts=[{'relativePath': p} for p in paths])
                  for num, result in [(2, 'FAILURE'), (1, 'SUCCESS'), (3, 'SUCCESS')]]
        return response(json.dumps({'builds': builds}).encode())

    def test_filter_and_download(self):
        self.assertEqual(jenkins.kinds('demo'), ['apk', 'aab'])
        rows = jenkins.list_builds('demo', 'apk')
        self.assertEqual([x['number'] for x in rows], [3, 1])
        self.assertEqual(rows[0]['file_name'], 'foo bar.apk')
        self.assertEqual(set(rows[0]), {'id', 'file_name', 'job', 'timestamp', 'number'})
        self.assertEqual(jenkins.list_builds('demo', 'aab')[0]['file_name'], 'foo.aab')
        self.send.side_effect = [self.builds(), response(b'file', **{'Content-Length': '4'})]
        result = jenkins.download('demo', 'apk', rows[0]['id'], self.target)
        self.assertEqual(result, rows[0])
        self.assertEqual(self.target.read_bytes(), b'file')
        self.assertEqual(self.send.call_args.args[0].url,
                         'https://example.invalid/ci/job/folder/job/job%201/3/artifact/release/foo%20bar.apk')
        self.assertTrue(all(call.args[0].method == 'GET' for call in self.send.call_args_list))

    def test_limit_counts_usable_builds_not_failed_attempts(self):
        config = json.loads(self.config.read_text())
        config['build_limit'] = 1
        self.config.write_text(json.dumps(config))
        self.assertEqual([r['number'] for r in jenkins.list_builds('demo', 'apk')], [3])

    def test_no_foreign_or_forged_ids(self):
        key = jenkins.list_builds('demo', 'apk')[0]['id']
        for app, kind, value in [('other', 'apk', key), ('demo', 'aab', key),
                                  ('demo', 'apk', '../bad'), ('demo', 'app', key)]:
            with self.assertRaises(StoreError):
                jenkins.download(app, kind, value, self.target)
        self.assertTrue(all('/api/json?' in x.args[0].url for x in self.send.call_args_list))

    def test_reject_bad_responses_and_cleanup(self):
        key = jenkins.list_builds('demo', 'apk')[0]['id']
        for bad in (response(b'fake', 302, Location='https://bad.invalid'), response(b'fake', 403),
                    response(b'fake', **{'Content-Type': 'text/html'}), response(b''),
                    response(b'a', **{'Content-Length': '2'}), response(b'12345'),
                    response(b'1', **{'Content-Length': '5'}), requests.Timeout('fake')):
            self.send.side_effect = [self.builds(), bad]
            with patch.object(jenkins, '_MAX_SIZE', 4), self.assertRaises(StoreError) as error:
                jenkins.download('demo', 'apk', key, self.target)
            self.assertNotIn('fake', str(error.exception))
            self.assertEqual(self.target.read_bytes(), b'')

    def test_bad_config_and_busy(self):
        with patch.object(jenkins, '_SLOTS') as slots:
            slots.acquire.return_value = False
            with self.assertRaises(StoreError):
                jenkins.list_builds('demo', 'apk')
        for text in ('{}', 'null', '{', '{"enabled":false}'):
            self.config.write_text(text)
            self.assertEqual(jenkins.kinds('demo'), [])
            with self.assertRaises(StoreError):
                jenkins.list_builds('demo', 'apk')
        self.send.assert_not_called()


if __name__ == '__main__':
    unittest.main()
