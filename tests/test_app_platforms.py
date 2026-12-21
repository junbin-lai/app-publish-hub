import unittest
from unittest.mock import patch

from app_store import web


class PlatformSelection(unittest.TestCase):
    def setUp(self):
        self.app = {'package_name': 'demo', 'huawei_harmony_package': 'demo.harmony'}
        self.credentials = {
            'google': {'apps': {'demo': 'mock.json'}},
            'apple': {'apps': {'demo': '123'}},
            'oppo': {'apps': {'other': {'client_id': 'a', 'client_secret': 'b'}}},
            'vivo': {'apps': {'demo': {'access_key': 'incomplete'}}},
        }

    def test_per_package_and_apple_read_only(self):
        result = web.app_platforms(self.app, self.credentials)
        self.assertEqual(result['query_platforms'], ['google', 'apple'])
        self.assertEqual(result['publish_platforms'], ['google'])
        self.credentials['apple']['api_key'] = dict(issuer_id='i', key_id='k', private_key_path='p')
        self.assertEqual(web.app_platforms(self.app, self.credentials)['publish_platforms'], ['google', 'apple'])
        self.app['query_only'] = True
        self.assertEqual(web.app_platforms(self.app, self.credentials)['publish_platforms'], [])

    def test_no_credentials_and_legacy_account(self):
        self.assertEqual(web.app_platforms(self.app, {})['query_platforms'], [])
        legacy = {'oppo': dict(client_id='a', client_secret='b')}
        self.assertEqual(web.app_platforms(self.app, legacy)['publish_platforms'], ['oppo'])
        legacy['oppo']['apps'] = {}
        self.assertEqual(web.app_platforms(self.app, legacy)['publish_platforms'], [])

    def test_harmony_only(self):
        cred = dict(client_id='a', client_secret='b', app_kind='harmony', app_id='1')
        result = web.app_platforms(self.app, {'huawei': {'apps': {'demo.harmony': cred}}})
        self.assertTrue(result['harmony_ready'])
        self.assertFalse(result['huawei_android_ready'])
        self.assertEqual(result['query_platforms'], ['huawei'])

    def test_empty_and_unconfigured_requests_never_call_store(self):
        with patch.object(web, 'get_catalog') as catalog, patch.object(web, 'get_adapter') as adapter, \
                patch.object(web, 'load_credentials', return_value=self.credentials):
            catalog.return_value.get_app.return_value = self.app
            for platform in ('', 'oppo', 'google,oppo', 'huawei_harmony'):
                with self.assertRaises(web.StoreError):
                    web.query_app_status('demo', platform)
            adapter.assert_not_called()
