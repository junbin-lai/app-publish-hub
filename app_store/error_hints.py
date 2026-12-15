"""平台错误的展示层。保留原文，只从受控文案生成可发往飞书的提示。"""
import ast
import json
import re


_UNKNOWN = '操作失败，暂时无法确定原因。请在发布看板查看原始错误信息，或联系管理员。'
_CONFLICT = '当前操作与苹果后台状态冲突，请前往 App Store Connect 确认最新状态后再操作。'
_DUPLICATE = '当前版本已添加到其他审核单，可能已有其他人员操作提审。请前往 App Store Connect 确认审核状态，若已提审则无需重复操作。'
_TIMEOUT = '连接苹果服务器超时，操作结果尚未确认。请先查看后台状态，避免重复提交。'
_HTTP = {
    '400': '苹果未接受本次请求，请检查提交的信息，或联系管理员查看错误详情。',
    '401': '苹果开发者账号身份验证失败，请稍后重试。如仍失败，请联系管理员检查密钥。',
    '403': '当前账号无权执行此操作，请联系苹果开发者账号管理员检查应用授权。',
    '404': '未找到对应的应用、版本或审核记录，请确认信息是否正确或已被删除。',
    '409': _CONFLICT,
    '429': '苹果接口请求过于频繁，请稍后重试。',
    '504': _TIMEOUT,
}
_STATES = {
    'WAITING_FOR_REVIEW': '当前版本已提交，正在等待苹果审核，无需重复提审。',
    'IN_REVIEW': '当前版本正在审核中，请等待审核结果，无需重复提审。',
    'PENDING_DEVELOPER_RELEASE': '当前版本已审核通过，正在等待发布。如需上线，请操作立即发布。',
    'READY_FOR_SALE': '当前版本已上架，无需重复操作。如需更新，请使用新的版本号。',
    'PROCESSING_FOR_APP_STORE': '苹果正在处理上架，请耐心等待，无需重复操作。',
    'PENDING_APPLE_RELEASE': '当前版本正在等待苹果发布，请确认发布安排，无需重复提审。',
    'REJECTED': '当前版本审核未通过，请前往 App Store Connect 查看拒绝原因，处理后重新提审。',
    'METADATA_REJECTED': '商店资料审核未通过，请前往 App Store Connect 查看拒绝原因并修改资料。',
}
_FIELDS = {
    'whatsNew': '更新说明', 'description': '应用描述', 'keywords': '关键词',
    'supportUrl': '技术支持网址', 'privacyPolicyUrl': '隐私政策网址',
    'marketingUrl': '营销网址', 'promotionalText': '宣传文本', 'copyright': '版权信息',
    'demoAccountName': '审核测试账号', 'demoAccountPassword': '审核测试密码',
    'contactFirstName': '审核联系人名字', 'contactLastName': '审核联系人姓氏',
    'contactEmail': '审核联系邮箱', 'contactPhone': '审核联系电话',
    'versionString': '版本号', 'releaseType': '发布方式', 'earliestReleaseDate': '定时发布时间',
}
_LANGS = {'zh-Hant': '繁体中文', 'zh-Hans': '简体中文', 'zh-TW': '繁体中文',
          'zh-CN': '简体中文', 'en-US': '美国英语', 'en-GB': '英国英语', 'ja': '日语', 'ko': '韩语'}

# 仅使用可确认的描述。不同接口的同一个 HTTP 409 可能完全不同。
_RULES = [
    (r'item_part_of_another_submission|already (?:present in|added to) another reviewsubmission', _DUPLICATE),
    (r'do not belong to the same app', '审核单与应用不匹配，请联系管理员检查应用配置及审核记录。'),
    (r'already (?:has|exists).*review submission|another (?:open |active )?review submission', '存在其他未完成的审核单，请前往 App Store Connect 确认后再提审。'),
    (r'协议未签|agreement.*(?:expired|missing|must be signed|not signed|pending)|contract.*(?:expired|not in effect|not valid)', '苹果开发者协议需要更新或确认，请联系账号持有人处理后重试。'),
    (r'export compliance|usesnonexemptencryption|encryption declaration', '请前往 TestFlight 检查并完成当前构建包的出口合规声明后重新提审。'),
    (r'age.?rating|年龄分级声明缺少|socialmediaagerestricted', '年龄分级信息需要完善，请前往 App Store Connect 核对并完成分级问卷后重新提审。'),
    (r'privacy policy|privacypolicyurl', '请前往 App Store Connect 检查并补充隐私政策信息。'),
    (r'app privacy|privacy details|data usage', '请前往 App Store Connect 检查并完成应用隐私声明。'),
    (r'screenshot', '应用截图不符合要求，请前往 App Store Connect 核对对应语言和设备的截图。'),
    (r'demo account|demoaccount', '请检查审核所需的测试账号和密码，补充完整后重新提审。'),
    (r'contact information|review contact', '请检查审核联系人姓名、电话和邮箱，补充完整后重新提审。'),
    (r'未找到版本.*构建|missing build|select a build|build (?:is )?required|relationship.required.*\bbuild\b', '未找到可用构建包，请确认对应版本已上传至 TestFlight、处理完成且已完成出口合规声明。'),
    (r'build.*(?:processing failed|failed to process|invalid binary)', '构建包处理失败，请联系开发人员查看苹果返回的原因并重新上传。'),
    (r'build.*(?:still processing|being processed|is processing)', '苹果正在处理构建包，请等待处理完成后重新提审。'),
    (r'build.*(?:expired|not available|unavailable)', '当前构建包已过期或不可用，请重新选择有效的构建包。'),
    (r'build.*(?:does not match|mismatch|different version|not compatible)', '当前构建包与提审版本不匹配，请重新选择对应版本的构建包。'),
    (r'version.*(?:higher than|greater than|lower than|must be increased)', '版本号必须高于之前的版本，请修改版本号后重试。'),
    (r'version.*(?:already exists|already been used|duplicate)|attribute\.duplicate.*versionstring', '当前版本号已存在，请检查是否选对了版本，避免重复创建。'),
    (r'versionstring.*(?:invalid|format)|attribute\.(?:invalid|type).*versionstring', '版本号格式不符合苹果要求，请检查版本号，例如 6.24.0。'),
    (r'earliestreleasedate.*(?:future|past)|release date.*(?:future|past)', '定时发布时间必须晚于当前时间，请重新选择。'),
    (r'必须先选择「定时上线」', '已选择定时发布，请先设置上线时间。'),
    (r'定时发布时间无法解析', '定时发布时间格式不正确，请重新选择。'),
    (r'发布方式无效|releasetype', '发布方式不符合苹果要求，请重新选择发布方式。'),
    (r'没有「审核通过、待开发者发布」', '当前没有审核通过且等待发布的版本，无需执行立即发布。'),
    (r'not editable|cannot be edited', '当前信息暂时不可编辑，请前往 App Store Connect 确认版本状态。'),
    (r'发布需要提供 version_name', '请填写提审版本号，例如 6.24.0。'),
    (r'需要数字 app store id|缺少 app_id|没有商店版本记录|查询无结果|未配置包名', '未找到应用或对应版本，请联系管理员核对苹果商店的应用编号。'),
    (r'私钥.*不存在|签名自检失败', '苹果发布密钥文件不存在或无法使用，请联系管理员检查密钥配置。'),
    (r'未配置.*密钥|需要配置.*api_key|issuer_id|private_key_path', '当前应用尚未配置完整的苹果发布凭证，请联系管理员处理。'),
    (r'timed? ?out|超时', _TIMEOUT),
    (r'connection (?:reset|refused|aborted)|network is unreachable|name resolution|nodename nor servname|ssl:|证书验证失败', '无法连接苹果服务器，请检查网络连接并确认后台状态后重试。'),
]


def _leaves(errors, depth=0):
    if depth > 10 or not isinstance(errors, list):
        return
    for error in errors:
        if not isinstance(error, dict):
            continue
        meta = error.get('meta')
        groups = meta.get('associatedErrors') if isinstance(meta, dict) else None
        if isinstance(groups, dict) and any(groups.values()):
            for path, items in groups.items():
                for child, context in _leaves(items, depth + 1):
                    yield child, str(path) + ' ' + context
        else:
            yield error, ''


def _parse(raw):
    # 历史记录既有 JSON，也有 StoreError 拼接的 Python 字典 repr。
    start = raw.find('{')
    if start >= 0 and len(raw) - start <= 65536:
        payload = raw[start:raw.rfind('}') + 1]
        for parse in (json.loads, ast.literal_eval):
            try:
                data = parse(payload)
                if isinstance(data, dict):
                    return list(_leaves(data.get('errors')))
            except (SyntaxError, ValueError, TypeError, RecursionError, OverflowError):
                continue
    return []


def _locale(text):
    match = re.search(r'\b(?:zh-(?:Hans|Hant|TW|CN)|[a-z]{2}-[A-Z]{2}|ja|ko)\b', text)
    if not match:
        return ''
    tag = match.group()
    return _LANGS.get(tag, tag) + '：'


def _reason(text):
    lower = text.lower()
    if 'item_part_of_another_submission' in lower:
        return _DUPLICATE
    for state, message in _STATES.items():
        if re.search(r'(?i)\b(?:current state|state is|in state|appStoreState)\s*[:=]?\s*[\'\"]?' + state + r'\b', text):
            return message
    for pattern, message in _RULES:
        if re.search(pattern, lower):
            return message
    fields = [label for key, label in _FIELDS.items() if re.search(r'\b' + key + r'\b', text, re.I)]
    if fields:
        names = '、'.join(fields)
        if re.search(r'required|missing|must (?:provide|supply)|cannot be blank', lower):
            return f'缺少{names}，请前往 App Store Connect 补充后重试。'
        if re.search(r'too.long|maximum length|exceed|too many characters', lower):
            return f'{names}超出苹果允许的长度，请精简后重试。'
        return f'{names}不符合苹果要求，请检查后重试。'
    return ''


def _apple(raw, state):
    if raw == '已手动停止':
        return raw
    issues = []
    if '本地化元数据缺失' in raw:
        for lang, field in re.findall(r'\b([a-z]{2}(?:-[A-Za-z]{2,4})?)\.(\w+)', raw):
            if field in _FIELDS:
                issues.append(f'{_LANGS.get(lang, lang)}：缺少{_FIELDS[field]}，请补充后重试。')
    entries = _parse(raw)
    status = re.search(r'HTTP (\d{3})', raw)
    http = status.group(1) if status else ''
    # 认证、限流和服务端错误中的资源路径不代表资料存在问题。
    if http in ('401', '403', '404', '429', '504') and not entries:
        return _HTTP[http]
    if http.startswith('5') and http != '504':
        return '苹果服务器暂时异常，请确认后台操作结果后再重试。'
    for error, context in entries:
        text = ' '.join(str(error.get(k) or '') for k in ('code', 'title', 'detail', 'source')) + ' ' + context
        http = http or str(error.get('status') or '')
        reason = _reason(text)
        if not reason and '年龄分级声明缺少' in raw:
            reason = _reason('年龄分级声明缺少')
        if not reason and len(entries) > 1:
            reason = _HTTP.get(str(error.get('status')), _UNKNOWN)
        if reason:
            issues.append(_locale(text) + reason)
    if not entries and not issues:
        reason = _reason(raw[:65536])
        if reason:
            issues.append(_locale(raw) + reason)
    if issues:
        unique = list(dict.fromkeys(issues))
        if len(unique) == 1:
            return unique[0]
        return '请处理以下问题：\n' + '\n'.join(f'{i}. {s}' for i, s in enumerate(unique, 1))
    if http == '409':
        if state in _STATES:
            return _STATES[state]
        if '/appStoreVersionReleaseRequests' in raw:
            return '当前版本暂不满足上线条件，请确认是否已审核通过且正在等待开发者发布。'
    return _HTTP.get(http, _UNKNOWN)


def error_hint(platform, raw, state=''):
    """其他平台返回空字符串，调用方沿用原始文案。"""
    if platform != 'apple':
        return ''
    return _apple(str(raw or ''), state)


def needs_version_state(raw):
    return 'HTTP 409' in raw and error_hint('apple', raw) == _CONFLICT


def failure_text(item):
    raw = item.get('error') or item.get('message') or '未成功'
    return item.get('hint') or error_hint(item.get('platform'), raw) or raw


def add_hints(task):
    """给 API 快照补充提示，兼容旧历史；不覆盖原始字段。"""
    for item in (task.get('errors') or []) + (task.get('results') or []):
        if not item.get('ok') and item.get('platform') == 'apple' and not item.get('hint'):
            item['hint'] = failure_text(item)
    return task
