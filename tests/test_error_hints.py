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
        self.assertIn('冲突', error_hint('google', 'HTTP 409'))
        self.assertFalse(error_hint('unknown', 'HTTP 409'))

    def test_feishu_card_and_sheet(self):
        task = {'status': 'error', 'errors': [{'platform': 'apple', 'error': DUPLICATE},
                                              {'platform': 'google', 'error': 'HttpError 403 The caller does not have permission'}],
                'results': [{'platform': 'apple', 'ok': False, 'message': 'unknown details'}]}
        with patch.dict(feishu_bot._ENV, board_url=''):
            card = feishu_bot.build_publish_card(task, '测试')
            sheet = feishu_bot._publish_values(task, '测试')
        for result in (card, sheet):
            text = json.dumps(result, ensure_ascii=False)
            self.assertIn('其他审核单', text)
            self.assertIn('服务账号', text)
            self.assertIn('原始错误信息', text)
            for forbidden in ('HTTP 409', 'test-private-id', 'unknown details', 'STATE_ERROR', 'HttpError'):
                self.assertNotIn(forbidden, text)

    def test_android_store_rules(self):
        cases = [
            ('google', '上传失败: HTTP 400: Version code 135 has already been used.', '内部版本号已使用'),
            ('google', 'Android App Bundle is signed with the wrong key.', '上传密钥'),
            ('google', 'Google Play 查询失败（服务账号无权访问该应用，请到 Play Console 检查权限）: <HttpError 403 quota exceeded>', '配额'),
            ('google', 'Google Play edit 已失效（提交前被删除/取代）', '发布草稿已失效'),
            ('google', '没有处于分阶段发布（inProgress）的版本，无需全量发布', '无需重复操作'),
            ('google', '该版本的 APK 还在生成中', '稍后再下载'),
            ('google', 'HTTP 403 accessNotConfigured', '启用'),
            ('huawei_android', '华为提交超时（APK 仍在处理）', '仍在处理'),
            ('huawei_harmony', '所选版本与 AGC 当前待发布版本不一致', '软件包管理'),
            ('huawei', '华为 /api/publish: [204144660] parsing', '仍在处理'),
            ('oppo', 'OPPO 提交被拒绝: 版本号已存在', '内部版本号'),
            ('oppo', 'OPPO /resource/v1/app/upd: token expired', '身份验证'),
            ('vivo', 'vivo 上传 APK 未返回 serialnumber: {}', '上传编号'),
            ('vivo', 'vivo 请求超时: read timed out', '避免重复提交'),
            ('honor', '荣耀未返回上传路径: {}', '上传信息'),
            ('honor', '荣耀未找到 com.example 的 appId', '应用编号'),
            ('xiaomi', '小米公钥证书不存在: /private/test', '公钥证书'),
            ('xiaomi', '小米: 当前状态不允许（小米侧状态限制：同一版本已在审核中/重复提交）', '是否已有版本'),
            ('qq', '应用宝: 待发布 versionCode(11) 小于线上版本号(12)，平台不允许更新', '高于已发布版本'),
            ('qq', '应用宝: 定时发布时间至少需在提交审核 6 小时后（平台规则）', '30 天'),
            ('qq', '应用宝 COS 上传失败: HTTP 503', '服务暂时异常'),
        ]
        for platform, raw, expected in cases:
            with self.subTest(platform=platform, raw=raw):
                self.assertIn(expected, error_hint(platform, raw))

    def test_dual_huawei(self):
        hint = error_hint('huawei', 'Harmony: 所选版本与 AGC 当前待发布版本不一致（另一部分已提交成功，请勿重复提交）')
        self.assertIn('鸿蒙：', hint)
        self.assertIn('安卓已提交成功', hint)
        android = error_hint('huawei', 'Android 包: HTTP 503（另一部分已提交成功，请勿重复提交）')
        self.assertIn('商店服务暂时异常', android)
        self.assertIn('鸿蒙已提交成功', android)
        self.assertNotIn('可能已有审核任务', android)
        both = error_hint('huawei', 'Android 包: 华为 APK 不存在: /private/a.apk；Harmony: 凭证缺 app_id')
        self.assertIn('安卓：没有找到安装包', both)
        self.assertIn('鸿蒙：请联系管理员', both)
        self.assertNotIn('提交成功', both)

    def test_all_stores_preserve_raw_and_hide_unknown_details(self):
        for platform in ('google', 'oppo', 'honor', 'huawei', 'xiaomi', 'qq', 'vivo', 'apple'):
            with self.subTest(platform=platform), patch.dict(feishu_bot._ENV, board_url=''):
                raw = 'secret-raw <html> /private/key'
                item = {'platform': platform, 'ok': False, 'message': raw}
                task = {'results': [item, {'platform': 'other', 'ok': True, 'message': 'ok'}], 'status': 'error'}
                add_hints(task)
                self.assertEqual(item['message'], raw)
                self.assertIn('原始错误信息', item['hint'])
                self.assertNotIn('hint', task['results'][1])
                for result in (feishu_bot.build_publish_card(task, '测试'), feishu_bot._publish_values(task, '测试')):
                    self.assertNotIn('secret-raw', str(result))
                self.assertEqual(error_hint(platform, '已手动停止'), '已手动停止')

    def test_api_failures(self):
        for path, method, expected in [('/api/google/bundles', '_api_google_bundles', '服务账号'),
                                      ('/api/harmony/versions', '_api_harmony_versions', '操作权限'),
                                      ('/api/apple/builds', '_api_apple_builds', '无权')]:
            handler = Mock(path=path)
            handler._check_auth.return_value = None
            getattr(handler, method).side_effect = StoreError('HTTP 403')
            with patch.object(web, '_json_response') as send:
                web.Handler.do_GET(handler)
                payload = send.call_args.args[1]
                self.assertEqual(payload['error'], 'HTTP 403')
                self.assertIn(expected, payload['hint'])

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
