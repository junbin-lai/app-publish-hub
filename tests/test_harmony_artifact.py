"""Offline tests only: no AGC credentials or real network calls."""
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import requests

from app_store.base import StoreError, TaskKilledError
from app_store.harmony_meta import read_harmony_meta
from app_store.models import Release
from app_store.stores.huawei import HuaweiAdapter


def build(path, debug=False, signed=True):
    hap = io.BytesIO()
    with zipfile.ZipFile(hap, 'w') as z:
        z.writestr('module.json', json.dumps({'app': dict(bundleName='example.app', versionName='1.1',
                                                        versionCode=21, buildMode='release', debug=debug)}))
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('pack.info', json.dumps({'summary': {'app': {'bundleName': 'example.app',
                                                                'version': {'name': '1.1', 'code': 21}}}}))
        z.writestr('entry.hap', hap.getvalue())
        if signed:  # Synthetic footer for exercising the structural check, not a trusted signature.
            z.fp.write(bytes(64) + struct.pack('<IQ16sI', 1, 96, b'<hap sign block>', 3))
            z.start_dir = z.fp.tell()


class HarmonyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / 'release.app'
        build(self.path)
        self.selection = dict(version_name='1.1', version_code=21, artifact_path=str(self.path),
                              sha256=hashlib.sha256(self.path.read_bytes()).hexdigest())
        self.release = Release('example.android', '9', 99, metadata={
            'harmony_package': 'example.app', 'harmony_version': self.selection})
        self.adapter = HuaweiAdapter({'apps': {'example.app': dict(app_id='app', client_id='mock', app_kind='harmony')}})
        self.url = {'urlInfo': dict(method='PUT', url='https://example.obs.cn-north-4.myhuaweicloud.com/file',
                                    headers={'Authorization': 'OBS mock'}, objectId='object')}
        self.ready = {'ret': {'code': 0}, 'pkgStateList': [{'pkgId': 'P', 'successStatus': 0}]}
        self.info = {'appInfo': dict(versionNumber='1.1', versionCode=21, versionId='V', releaseState=7)}
        self.row = dict(version_id='V', version_name='1.1', version_code=21, state=7, release_type=1, package_id='P')
        self.adapter._get = Mock(side_effect=[self.url, self.ready, self.info])
        self.adapter._put = Mock(return_value={'packageId': 'P'})
        self.adapter._post = Mock()
        self.adapter.list_harmony_versions = Mock(return_value=[self.row])
        self.plan = dict(mode='upload', version_id='V', package_id='previous')
        self.release.metadata.update(harmony_action='upload', harmony_plan=self.plan)
        self.adapter.harmony_plan = Mock(return_value=self.plan)
        receipts = patch('app_store.stores.huawei._verified_drafts', {})
        receipts.start()
        self.addCleanup(receipts.stop)
        def upload(url, **kwargs):
            self.assertFalse(kwargs['allow_redirects'])
            self.assertEqual(kwargs['headers']['Authorization'], 'OBS mock')
            self.assertEqual(kwargs['data'].read(), self.path.read_bytes())
            return Mock(status_code=200)
        net = patch('requests.put', side_effect=upload)
        self.upload = net.start()
        self.addCleanup(net.stop)

    def test_parser(self):
        self.assertEqual(read_harmony_meta(self.path), dict(package_name='example.app', version_name='1.1', version_code=21))
        for options in [dict(debug=True), dict(signed=False)]:
            build(self.path, **options)
            with self.assertRaises(StoreError):
                read_harmony_meta(self.path)
        self.path.write_bytes(b'not a zip')
        with self.assertRaises(StoreError):
            read_harmony_meta(self.path)

    def test_dry_run_and_changed_file(self):
        self.adapter.publish(self.release, dry_run=True)
        self.path.write_bytes(b'changed')
        with self.assertRaises(StoreError):
            self.adapter.publish(self.release)
        self.adapter._get.assert_not_called()
        self.upload.assert_not_called()
        self.adapter._post.assert_not_called()

    @patch('time.sleep')
    def test_wait_verify_submit(self, sleep):
        parsing = {'ret': {'code': 0}, 'pkgStateList': [{'pkgId': 'P', 'successStatus': 1}]}
        self.adapter._get.side_effect = [self.url, {'ret': {'code': 204144719}}, parsing, self.ready, self.info]
        result = self.adapter.publish(self.release)
        self.assertEqual(result.remote_reference, 'V')
        self.assertEqual(sleep.call_count, 2)
        self.upload.assert_called_once()
        self.adapter._put.assert_called_once_with('/api/publish/v3/app-package-info', 'example.app',
            query={'appId': 'app', 'releaseType': 1, 'releasePhase': 0},
            body={'fileName': 'release.app', 'objectId': 'object'})
        self.adapter._post.assert_called_once_with('/api/publish/v3/app-submit', 'example.app', query={'appId':'app'},
            body={'releaseType': 1, 'releasePhase': 0}, extra_headers={'appId':'app'})

    @patch('time.sleep')
    def test_compile_recovers_without_reupload(self, sleep):
        self.adapter._get.side_effect = [self.url, requests.ConnectTimeout(), requests.ReadTimeout(),
            {'ret': {'code': 204144719}}, requests.ConnectionError(), self.ready, self.info]
        self.adapter.publish(self.release)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual([c.args[1]['pkgIds'] for c in self.adapter._get.call_args_list[1:-1]], ['P'] * 5)
        self.upload.assert_called_once()
        self.adapter._put.assert_called_once()
        self.adapter._post.assert_called_once()

    @patch('time.sleep')
    def test_compile_unconfirmed_stops_before_submit(self, sleep):
        from app_store.error_hints import error_hint
        self.adapter._get.side_effect = [self.url] + [requests.ConnectTimeout()] * 3
        self.release.metadata['_step_cb'] = Mock()
        with self.assertRaisesRegex(StoreError, '连续 3 次') as err:
            self.adapter.publish(self.release)
        self.assertIn('未确认解析结果', error_hint('huawei', str(err.exception)))
        self.assertIn('packageId=P', str(self.release.metadata['_step_cb'].call_args_list))
        self.assertEqual(sleep.call_count, 2)
        self.upload.assert_called_once()
        self.adapter._put.assert_called_once()
        self.adapter._post.assert_not_called()

    @patch('time.sleep')
    def test_existing_draft_retries_only_list(self, sleep):
        self.release.metadata['harmony_version'] = dict(self.selection, version_id='V', package_id='P')
        for key in ('artifact_path', 'sha256'):
            del self.release.metadata['harmony_version'][key]
        self.adapter._get.side_effect = [self.info]
        del self.adapter.list_harmony_versions, self.adapter._post
        self.adapter._headers = Mock(return_value={})
        response = Mock(status_code=200)
        response.json.return_value = {'ret': {'code': 0}, 'versionList': [dict(versionId='V', state=7,
            releaseType=1, packageList=[dict(packageId='P', versionName='1.1', versionCode=21)])]}
        with patch('requests.request', side_effect=[requests.ConnectTimeout(), requests.ReadTimeout(),
                                                    response, response]) as req:
            self.adapter.publish(self.release)
        self.assertEqual([c.args[1].split('/')[-1] for c in req.call_args_list], ['list'] * 3 + ['app-submit?appId=app'])
        self.upload.assert_not_called()
        self.adapter._put.assert_not_called()

    @patch('time.sleep')
    def test_list_unavailable_no_submit(self, sleep):
        del self.adapter.list_harmony_versions, self.adapter._post
        self.adapter._headers = Mock(return_value={})
        with patch('requests.request', side_effect=requests.ConnectTimeout()) as req:
            with self.assertRaisesRegex(StoreError, '版本列表查询连续 3 次'):
                self.adapter.publish(self.release)
        self.assertEqual([c.args[1].split('/')[-1] for c in req.call_args_list], ['list'] * 3)
        self.upload.assert_called_once()
        self.adapter._put.assert_called_once()

    def test_old_draft_no_upload(self):
        self.release.metadata['harmony_version'] = dict(version_name='1.1', version_code=21, version_id='V')
        self.adapter._get.side_effect = [self.info]
        self.adapter.publish(self.release)
        self.upload.assert_not_called()
        self.adapter._put.assert_not_called()
        self.adapter._post.assert_called_once()

    def test_draft_and_verified_reuse(self):
        self.release.metadata['harmony_draft_only'] = True
        result = self.adapter.publish(self.release)
        self.assertEqual(result.state.value, 'draft')
        self.adapter._post.assert_not_called()
        self.adapter._get.side_effect = None
        self.adapter._get.return_value = self.info
        del self.adapter.harmony_plan
        plan = self.adapter.harmony_plan('example.app', self.selection)
        self.assertEqual(plan['mode'], 'reuse')
        self.release.metadata.update(harmony_draft_only=False, harmony_action='reuse', harmony_plan=plan)
        self.adapter.publish(self.release)
        self.upload.assert_called_once()
        self.adapter._post.assert_called_once()

    def test_unknown_digest_needs_explicit_choice(self):
        self.adapter._get.side_effect = None
        self.adapter._get.return_value = self.info
        del self.adapter.harmony_plan
        plan = self.adapter.harmony_plan('example.app', self.selection)
        self.assertEqual(plan['mode'], 'choose')
        self.release.metadata.update(harmony_plan=plan, harmony_action='', harmony_draft_only=True)
        with self.assertRaises(StoreError):
            self.adapter.publish(self.release)
        self.release.metadata['harmony_action'] = 'reuse'
        self.adapter.publish(self.release)
        self.adapter._post.assert_not_called()
        self.adapter._put.assert_not_called()
        self.upload.assert_not_called()

    def test_changed_draft_before_bind(self):
        self.adapter.harmony_plan.side_effect = [self.plan, dict(self.plan, package_id='another')]
        with self.assertRaisesRegex(StoreError, '状态已变化'):
            self.adapter.publish(self.release)
        self.adapter._put.assert_not_called()
        self.adapter._post.assert_not_called()

    def test_block_review_pending_and_downgrade(self):
        del self.adapter.harmony_plan
        self.adapter._get.side_effect = None
        for state in [3, 4, 5, 12, 7]:
            self.adapter._get.return_value = {'appInfo': dict(self.info['appInfo'], releaseState=state, onShelfVersionCode=22)}
            with self.assertRaisesRegex(StoreError, '审核中|低于线上'):
                self.adapter.publish(self.release)
        self.upload.assert_not_called()

    def test_draft_rejects_mixed_platforms(self):
        from app_store.web import Handler
        for extra in [dict(platform='all'),dict(apk_path='x'),dict(aab_path='y'),dict(apple_build={'id':'z'}),dict(auto_review=True)]:
            body = dict(platform='huawei', auto_review=False)
            body.update(extra)
            with self.assertRaisesRegex(StoreError, '仅保存鸿蒙草稿'):
                Handler._api_publish(Mock(), body, draft_only=True)

    def test_wrong_package(self):
        self.row['package_id'] = 'other'
        with self.assertRaises(StoreError):
            self.adapter.publish(self.release)
        self.adapter._post.assert_not_called()

    def test_compilation_failed(self):
        self.ready['pkgStateList'][0]['successStatus'] = 2
        with self.assertRaises(StoreError):
            self.adapter.publish(self.release)
        self.adapter._post.assert_not_called()

    def test_obs_china_endpoint(self):
        host = 'example.obs.cn-north-2.myhuaweicloud.cn'
        self.url['urlInfo']['url'] = 'https://' + host + '/file'
        self.url['urlInfo']['headers']['Host'] = host
        self.release.metadata['harmony_draft_only'] = True
        self.adapter.publish(self.release)
        self.upload.assert_called_once()
        self.adapter._post.assert_not_called()

    def test_obs_invalid_hosts(self):
        from app_store.error_hints import error_hint
        for host in ('fake-myhuaweicloud.cn', 'obs.myhuaweicloud.cn.invalid', 'user@obs.myhuaweicloud.cn',
                     'obs.myhuaweicloud.cn:8080', 'obs.myhuaweicloud.cn'):
            self.url['urlInfo']['url'] = 'https://' + host + '/file'
            self.url['urlInfo']['headers']['Host'] = 'other.invalid'
            self.adapter._get.side_effect = [self.url]
            with self.assertRaises(StoreError) as error:
                self.adapter.publish(self.release)
            self.assertIn('未上传', error_hint('huawei', str(error.exception)))
        self.upload.assert_not_called()
        self.adapter._put.assert_not_called()

    def test_bad_obs(self):
        self.url['urlInfo']['url'] = 'http://127.0.0.1/'
        with self.assertRaises(StoreError):
            self.adapter.publish(self.release)
        self.upload.assert_not_called()
        self.adapter._put.assert_not_called()

    def test_cancel(self):
        self.release.metadata['_progress_cb'] = Mock(side_effect=TaskKilledError)
        with self.assertRaises(TaskKilledError):
            self.adapter.publish(self.release)
        self.adapter._put.assert_not_called()
        self.adapter._post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
