import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app_store import feishu_bot, web
from app_store.base import StoreError
from app_store.error_hints import add_hints, error_hint, needs_version_state
from app_store.stores.apple import AppleAdapter


def response(*issues, encode=str):
    data = {'errors': [{'code': 'STATE_ERROR.ENTITY_STATE_INVALID', 'status': '409',
                        'meta': {'associatedErrors': {'/appStoreVersions/123': list(issues)}}}]}
    return 'Apple 添加审核项目失败: App Store Connect API POST /reviewSubmissionItems 失败: HTTP 409 ' + encode(data)


DUPLICATE = response({'code': 'STATE_ERROR.ITEM_PART_OF_ANOTHER_SUBMISSION',
                      'detail': 'Already added to another reviewSubmission with id test-private-id'})


class ErrorHintsTest(unittest.TestCase):
    def test_nested_duplicate_and_history(self):
        task = {'errors': [{'platform': 'apple', 'error': DUPLICATE}]}
        item = add_hints(task)['errors'][0]
        self.assertEqual(item['error'], DUPLICATE)
        self.assertIn('其他审核单', item['hint'])
        self.assertFalse(needs_version_state(DUPLICATE))
        self.assertNotIn('其他审核单', error_hint('apple', 'HTTP 409 unrelated'))

    def test_localizations_and_deduplication(self):
        field = {'code': 'ENTITY_ERROR.ATTRIBUTE.REQUIRED', 'detail': 'zh-Hant',
                 'source': {'pointer': '/data/attributes/whatsNew'}}
        hint = error_hint('apple', response(field, field, {'detail': 'missing export compliance'}, encode=json.dumps))
        self.assertEqual(hint.count('繁体中文：缺少更新说明'), 1)
        self.assertIn('2. 请前往 TestFlight', hint)
        self.assertIn('关键词', error_hint('apple', 'Apple 本地化元数据缺失：zh-Hant.keywords、en-US.description。'))

    def test_network_and_fallback(self):
        for raw, expected in [('HTTP 401', '身份验证'), ('HTTP 403', '无权'), ('HTTP 404', '未找到'),
                              ('HTTP 409 {bad}', '冲突'), ('HTTP 429', '频繁'), ('HTTP 503', '服务器'),
                              ('HTTP 504', '超时'), ('timed out', '超时'), ('unrecognized', '原始错误'),
                              ('已手动停止', '已手动停止'), ('HTTP 409 not editable', '不可编辑'),
                              ('HTTP 409 build is processing', '处理构建包')]:
            with self.subTest(raw=raw):
                self.assertIn(expected, error_hint('apple', raw))
        self.assertFalse(error_hint('google', 'HTTP 409'))

    def test_feishu_card_and_sheet(self):
        task = {'status': 'error', 'errors': [{'platform': 'apple', 'error': DUPLICATE},
                                              {'platform': 'google', 'error': '其他平台原文'}],
                'results': [{'platform': 'apple', 'ok': False, 'message': 'unknown details'}]}
        with patch.dict(feishu_bot._ENV, board_url=''):
            card = feishu_bot.build_publish_card(task, '测试')
            sheet = feishu_bot._publish_values(task, '测试')
        for result in (card, sheet):
            text = json.dumps(result, ensure_ascii=False)
            self.assertIn('其他审核单', text)
            self.assertIn('其他平台原文', text)
            self.assertIn('原始错误信息', text)
            for forbidden in ('HTTP 409', 'test-private-id', 'unknown details', 'STATE_ERROR'):
                self.assertNotIn(forbidden, text)

    def test_task_records_raw_and_hint(self):
        task = {'steps': []}
        with patch.object(web, '_TASKS', {'test': task}):
            web._record_error('test', 'apple', ['apple'], DUPLICATE)
        self.assertEqual(task['errors'][0]['error'], DUPLICATE)
        self.assertIn('其他审核单', task['errors'][0]['hint'])
        self.assertEqual(task['pstate']['apple'], 'error')

    def test_only_ambiguous_conflicts_trigger_read_only_lookup(self):
        release = SimpleNamespace(package_name='example', metadata={}, version_name='1.0')
        for raw, lookup in [(DUPLICATE, False), ('HTTP 409 conflict', True), ('HTTP 403', False)]:
            adapter = Mock(spec=AppleAdapter)
            adapter._get_app_store_version_id.return_value = 'version-id'
            adapter._publish_version.side_effect = StoreError(raw)
            adapter._asc_request_once.return_value = {'data': {'attributes': {'appStoreState': 'IN_REVIEW'}}}
            with self.assertRaises(StoreError) as caught:
                AppleAdapter.publish(adapter, release)
            self.assertEqual(str(caught.exception), raw)
            adapter._publish_version.assert_called_once()
            if lookup:
                adapter._asc_request_once.assert_called_once_with('GET', '/appStoreVersions/version-id')
                self.assertIn('正在审核', error_hint('apple', raw, caught.exception.apple_state))
            else:
                adapter._asc_request_once.assert_not_called()

    def test_lookup_failure_preserves_original_exception(self):
        release = SimpleNamespace(package_name='example', metadata={}, version_name='1.0')
        adapter = Mock(spec=AppleAdapter)
        adapter._get_app_store_version_id.return_value = 'version-id'
        original = StoreError('HTTP 409 conflict')
        adapter._publish_version.side_effect = original
        adapter._asc_request_once.side_effect = StoreError('HTTP 401')
        with self.assertRaises(StoreError) as caught:
            AppleAdapter.publish(adapter, release)
        self.assertIs(caught.exception, original)
        self.assertIn('冲突', error_hint('apple', original))

    def test_specific_fields_and_age_rating(self):
        self.assertIn('版本号已存在', error_hint('apple', response({
            'code': 'ENTITY_ERROR.ATTRIBUTE.DUPLICATE', 'source': {'pointer': '/data/attributes/versionString'}})))
        self.assertIn('年龄分级', error_hint('apple', '年龄分级声明缺少必填项\n' + response({'detail': 'invalid'})))
        self.assertIn('身份验证', error_hint('apple', 'GET /ageRatingDeclarations/123 失败: HTTP 401'))
