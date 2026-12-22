import unittest
from unittest.mock import patch

from app_store.error_hints import error_hint
from app_store.stores.apple import AppleAdapter, _AppleTransportError


class AppleTransportTests(unittest.TestCase):
    def setUp(self):
        self.adapter = AppleAdapter({'country': 'cn'})
        for name in ('time.sleep', 'ssl.create_default_context', 'http.client.HTTPSConnection'):
            mock = patch(name)
            self.connection = mock.start().return_value
            self.addCleanup(mock.stop)
        self.adapter._jwt_token = lambda: 'fake'
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{}'

    def test_connect_timeout(self):
        self.connection.connect.side_effect = OSError('[WinError 10060] 连接尝试失败')
        with self.assertRaisesRegex(_AppleTransportError, 'POST /v1/reviewSubmissions 建立连接'):
            self.adapter._asc_request('POST', '/reviewSubmissions')
        self.assertEqual(self.connection.connect.call_count, 3)
        self.connection.request.assert_not_called()
        self.assertIn('超时', error_hint('apple', 'App Store Connect API 请求失败: [WinError 10060] 连接尝试失败'))

    def test_get_timeout_then_success(self):
        self.response.read.side_effect = [TimeoutError(), b'{}']
        self.assertEqual(self.adapter._asc_request('GET', '/builds'), {})
        self.assertEqual(self.connection.request.call_count, 2)

    def test_submission_timeout_rechecks_without_replay(self):
        self.adapter._open_review_submission = lambda _: 'sub'
        self.adapter._submission_has_version = lambda *_: True
        self.response.read.side_effect = [TimeoutError(), b'{"data":{"id":"ver","attributes":{"appStoreState":"IN_REVIEW"}}}']
        self.adapter._submit_for_review('app', 'ver', '1.0')
        self.assertEqual([c.args[0] for c in self.connection.request.call_args_list], ['PATCH', 'GET'])

    def test_unknown_add_item_no_cleanup(self):
        self.adapter._open_review_submission = lambda _: ''
        self.adapter._submission_has_version = lambda *_: False
        self.response.read.side_effect = [b'{"data":{"id":"sub"}}', TimeoutError()]
        with self.assertRaises(_AppleTransportError):
            self.adapter._submit_for_review('app', 'ver', '1.0')
        self.assertEqual([c.args[0] for c in self.connection.request.call_args_list], ['POST', 'POST'])

    def test_failed_lookup_does_not_create_submission(self):
        self.response.status = 503
        with self.assertRaises(_AppleTransportError):
            self.adapter._submit_for_review('app', 'ver', '1.0')
        self.assertEqual([c.args[0] for c in self.connection.request.call_args_list], ['GET'] * 3)
