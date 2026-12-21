"""Exercise both package sources without touching production files or Jenkins."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app_store import web
from app_store.base import StoreError


class BuildImportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.handler = Mock()
        self.handler._build_app.return_value = {'package_name': 'demo', 'huawei_harmony_package': 'demo.harmony'}
        self.handler._catalog.return_value.all_apps.return_value = []
        for target, value in [('_builds_root', lambda: str(self.root)),
                              ('_json_response', lambda handler, payload: payload),
                              ('_PENDING_PATHS', {})]:
            ctx = patch.object(web, target, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_sources_are_independent_and_do_not_overwrite(self):
        def download(app, kind, key, target):
            Path(target).write_bytes(b'jenkins')
            return {'file_name': 'release.apk', 'number': 33, 'id': key}

        with patch.object(web.jenkins, 'download', download), patch.object(
                web, 'parse_build', return_value={'package_name': 'demo'}):
            remote = web.Handler._receive_build(self.handler, 'demo', 'apk', artifact_id='one')
            local = web.Handler._receive_build(self.handler, 'demo', 'apk', data=b'local', filename='release.apk')
        self.assertEqual(Path(remote['path']).read_bytes(), b'jenkins')
        self.assertEqual(Path(local['path']).read_bytes(), b'local')
        self.assertNotIn('artifact', local)
        self.assertEqual(remote['artifact']['number'], 33)

    def test_reject_mismatches_and_outside_files(self):
        with patch.object(web, 'parse_build', return_value={'package_name': 'wrong'}), self.assertRaises(StoreError):
            web.Handler._receive_build(self.handler, 'demo', 'aab', data=b'test', filename='x.aab')
        with patch.object(web, 'read_harmony_meta', return_value={'package_name': 'wrong'}), self.assertRaises(StoreError):
            web.Handler._receive_build(self.handler, 'demo', 'app', data=b'test', filename='x.app')
        self.assertFalse(any(p.is_file() for p in self.root.rglob('*')))
        with self.assertRaises(StoreError):
            web._harmony_artifact('/outside/fake.app', {})

    def test_auth_before_download(self):
        self.handler._build_app.side_effect = StoreError('denied')
        with patch.object(web.jenkins, 'download') as download, self.assertRaises(StoreError):
            web.Handler._receive_build(self.handler, 'demo', 'apk', artifact_id='one')
        download.assert_not_called()
