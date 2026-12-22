import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app_store.error_hints import error_hint
from app_store.models import Release
from app_store.stores.huawei import HuaweiAdapter
from app_store.upload_progress import apk_upload_name


class ApkNameTests(unittest.TestCase):
    def test_boundary_and_windows_path(self):
        exact = 'a' * 60 + '.apk'
        self.assertEqual(apk_upload_name('C:\\builds\\' + exact), exact)
        for name in ['b' + exact, '中文 安装包.APK', '...apk', '']:
            alias = apk_upload_name(name)
            self.assertRegex(alias, r'^[A-Za-z0-9_.-]+\.apk$')
            self.assertLessEqual(len(alias.encode()), 64)
        self.assertNotEqual(apk_upload_name(exact + '1.apk'), apk_upload_name(exact + '2.apk'))

    def test_android_upload_and_binding_match(self):
        with tempfile.TemporaryDirectory() as folder:
            apk = Path(folder) / ('release-' + 'x' * 52 + '-build-' + 'a' * 32 + '.apk')
            apk.write_bytes(b'original apk')
            expected = apk_upload_name(apk)
            for progress in (None, Mock()):
                with self.subTest(streaming=bool(progress)):
                    adapter = HuaweiAdapter({})
                    adapter._get = Mock(side_effect=[{'appids': [{'value': 'app'}]},
                        {'uploadUrl': 'https://upload.invalid', 'authCode': 'mock'}])
                    adapter._put = Mock()
                    adapter._submit_with_retry = Mock(return_value={})
                    release = Release('example.app', '1', 1, apk_path=str(apk), metadata={'_progress_cb': progress})

                    def receive(url, data, **kwargs):
                        if progress:
                            wire = data.read()
                            self.assertIn(f'filename="{expected}"'.encode(), wire)
                            self.assertIn(f'name="name"\r\n\r\n{expected}\r\n'.encode(), wire)
                            self.assertIn(b'original apk', wire)
                        else:
                            self.assertEqual(data['name'], expected)
                            name, stream = kwargs['files']['file']
                            self.assertEqual(name, expected)
                            self.assertEqual(stream.read(), b'original apk')
                        response = Mock()
                        response.json.return_value = {'result': {'UploadFileRsp': {
                            'ifSuccess': 1, 'fileInfoList': [{'fileDestUrl': 'dest'}]}}}
                        return response

                    with patch('requests.post', side_effect=receive):
                        adapter._publish_android(release)
                    self.assertEqual(adapter._put.call_args.kwargs['body']['files'],
                                     [{'fileName': expected, 'fileDestUrl': 'dest'}])
                    self.assertEqual(apk.read_bytes(), b'original apk')

    def test_filename_hint(self):
        raw = '204144662: Parameter(fileName) error: String ,length between 1 and 64, must input'
        self.assertIn('文件名', error_hint('huawei', raw))
