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
    if re.search(r'winerror\s*10060|连接超时|timed? ?out', raw, re.I):
        return _TIMEOUT
    if '网络中断' in raw:
        return '与苹果服务器的连接中断，请先核对 App Store Connect 的审核状态，避免重复提交。'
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


_GOOGLE_PERMISSION = '服务账号没有执行此操作的权限。请在 Play Console 的「用户和权限」中检查该应用的授权。'
_TIMEOUT_HINT = '连接商店超时，暂时无法确认操作结果。请先查看商店后台，避免重复提交。'
_NETWORK_HINT = '与商店的连接中断，请检查网络并确认后台操作结果后再重试。'
_AUTH_HINT = '商店身份验证失败，请联系管理员检查接口凭证是否正确、是否已过期。'
_PACKAGE_HINT = '未找到对应应用，请检查包名、应用编号，以及开发者账号是否已关联该应用。'
_VERSION_HINT = '安装包的内部版本号必须高于已发布版本，请联系开发人员提高版本号后重新打包。'
_UPLOAD_HINT = '商店未返回有效的上传信息，请稍后重试。如仍失败，请联系管理员检查上传权限。'

# 只输出固定文案，不将上游返回的路径、账号、临时下载链接等拼入通知。
_STORE_RULES = {
    'google': [
        (r'android publisher api.*(?:not been used|disabled)|accessnotconfigured|service_disabled', '请联系管理员，在服务账号所属的云项目中启用 Google Play 开发者接口。'),
        (r'edit 已失效|this edit has been deleted|editexpired|editnotfound|edit has expired', '本次发布草稿已失效，可能有其他人同时操作。请先检查 Play Console，确认未提交后再重新发布。'),
        (r'wrong key|wrong (?:upload )?certificate|signed with a different certificate|different signature', '安装包签名与 Google Play 登记的不一致，请使用正确的上传密钥重新打包。'),
        (r'only releases with status draft|only draft releases|draft app', '应用仍处于草稿状态，请到 Play Console 完成首次发布所需的设置。'),
        (r'changesnotsentforreview|changes cannot be sent for review automatically', '送审方式与应用设置不一致，请到 Play Console 的「发布概览」确认是否需要手动送审。'),
        (r'only one completed release|only one.*staged rollout|rollout.*already in progress', '当前发布轨道存在冲突，请在 Play Console 核对现有版本和分阶段发布进度。'),
        (r'没有处于分阶段发布', '当前没有可全量发布的分阶段版本，无需重复操作。'),
        (r'userfraction|rollout fraction', '分阶段发布比例不符合要求，请检查发布方式和比例。'),
        (r'无效轨道|track (?:was )?not found|invalid track', '发布轨道不可用，请确认已在 Play Console 创建并选择正确的轨道。'),
        (r'no existing users|doesn.t allow any existing users|shadowed by|does not allow any existing users', '现有用户无法升级到这个安装包，请检查内部版本号和支持的设备范围。'),
        (r'targets? api level|target sdk|targetsdkversion', '请联系开发人员核对 Google Play 的目标安卓系统版本要求，更新后重新打包。'),
        (r'包名不存在或账号无权访问|package (?:name )?not found|application not found', _PACKAGE_HINT),
        (r'没有.*service_account_json|服务账号 json 不存在', '未找到该应用的服务账号密钥，请联系管理员检查凭证配置和文件路径。'),
        (r'apk 还在生成中', 'Google Play 正在生成签名安装包，请稍后再下载。'),
        (r'未生成 universal|未找到该版本|version_code 必须是整数', '未找到可下载的完整安装包，请确认已上传对应版本的应用包，或选择其他版本。'),
        (r'下载结果异常|下载不完整', '下载的安装包不完整，请检查网络后重新下载。'),
        (r'caller does not have permission|insufficientpermissions|permission_denied', _GOOGLE_PERMISSION),
    ],
    'huawei': [
        (r'parameter\(filename\) error.{0,80}length between 1 and 64', '华为未接受安装包文件名，要求含扩展名在内为 1–64 个字符。请检查上传文件名后重试。'),
        (r'鸿蒙解析状态查询中断|鸿蒙解析等待结束', '鸿蒙包已上传并绑定，暂未确认解析结果，未提审。请在华为后台核对解析状态，无需立即重传。'),
        (r'华为草稿核对网络异常', '网络异常，暂时无法核对华为草稿。请刷新「华为草稿」并确认关联包，不要直接重新上传。'),
        (r'华为鸿蒙软件包解析失败或状态未知', '华为返回解析失败或未知状态，未提审。请查看软件包解析详情。'),
        (r'obs 上传地址|obs 上传参数', '华为返回的上传地址或签名参数未通过校验，鸿蒙包未上传、未送审。请检查发布中枢版本和 OBS 地址配置。'),
        (r'与 agc 当前待发布版本不一致', '所选鸿蒙版本与后台当前版本不一致。请在华为「软件包管理」中设为当前版本，或重新选择匹配的版本。'),
        (r'不是 harmonyos 应用|缺少? app_id|huawei_harmony_package', '请联系管理员核对鸿蒙应用的包名、应用编号和应用类型。'),
        (r'选择要提交的构建版本|需要 apk 包或 harmony', '请上传安卓安装包，或在鸿蒙构建列表中选择要提交的版本。'),
        (r'apk 仍在处理|\b(?:204144660|204144727)\b.{0,100}(?:pars|compil|解析|编译|try again)', '华为仍在处理安装包，请稍后在后台确认处理和提审状态，避免重复上传。'),
        (r'未返回上传地址|上传未返回文件信息|上传缺 filedesturl', _UPLOAD_HINT),
    ],
    'oppo': [(r'业务校验未通过', '提交未通过平台校验，请到 OPPO 开放平台核对版本资料和当前审核状态。')],
    'vivo': [(r'未返回 serialnumber', '未收到安装包上传编号，请在 vivo 开放平台确认上传结果后再提审。')],
    'honor': [(r'未返回上传路径|上传配置缺', _UPLOAD_HINT),
              (r'绑定.{0,30}(?:失败|错误)', '未能将安装包关联到版本，请在荣耀开发者后台检查已上传文件和版本状态。')],
    'xiaomi': [
        (r'小米侧状态限制|(?:result[\'"\s:=]+|^)-31\b', '小米当前不允许更新。请在小米开放平台确认是否已有版本在审核、应用是否下线或尚未首次发布。'),
        (r'公钥证书不存在', '未找到小米开放平台的公钥证书，请联系管理员检查证书和文件路径。'),
        (r'synchrotype', '小米发布类型配置有误，请联系管理员检查发布设置。'),
    ],
    'qq': [
        (r'至少需在提交审核 6 小时后|仅可选择 30 天内', '应用宝定时发布时间须在提审至少 6 小时后，且不超过 30 天，请重新选择。'),
        (r'获取上传信息失败', _UPLOAD_HINT),
    ],
}

_COMMON_RULES = [
    (r'缺少.*依赖|缺少 requests|no module named', '发布服务缺少运行组件，请联系管理员检查安装环境。'),
    (r'未配置包名|未配置 package_name|未找到.{0,180}的 appid|包名不存在', _PACKAGE_HINT),
    (r'凭证 apps 中没有|未配置.{0,30}凭证|缺少? (?:client_id|email/password|access_key)', '未配置该应用的完整商店凭证，请联系管理员核对包名和开发者账号配置。'),
    (r'(?:apk|安装包)\s*不存在|请提供 aab_path|需要 apk_path', '没有找到安装包，请重新选择或上传该平台需要的安装包。'),
    (r'online_time|定时发布时间必须晚于', '定时发布时间无效，请重新选择晚于当前时间的上线时间。'),
    (r'版本号.{0,25}(?:重复|已存在|已使用|已被使用)|version\s*code.{0,45}(?:already|duplicate)|apkupgradeversionconflict|apkversioncodealreadyused', '这个内部版本号已使用。请先核对已上传的版本，如需重新打包，请提高内部版本号。'),
    (r'小于线上版本号|版本号.{0,25}(?:过低|小于|高于|大于|低于)|version\s*code.{0,50}(?:higher|greater|lower|too low)', _VERSION_HINT),
    (r'包名.{0,20}(?:不一致|不匹配|不符)|package ?name.{0,40}(?:does not match|mismatch|must be)', '安装包的包名与目标应用不一致，请检查是否选择了正确的应用和安装包。'),
    (r'(?:apk|安装包|应用).{0,12}签名.{0,15}(?:不一致|不匹配|错误)|签名与.{0,20}不一致', '安装包签名不匹配，请联系开发人员使用该应用原有的签名重新打包。'),
    (r'签名验证失败|签名错误|验签失败|invalid signature|invalid_client|invalid_grant|invalid_token|token.{0,12}(?:expired|invalid|失效|过期)|unauthenticated', _AUTH_HINT),
    (r'审核中|正在审核|重复提交|already (?:submitted|in review)', '可能已有审核任务，请先在商店后台确认提审状态，避免重复提交。'),
    (r'更新说明.{0,15}(?:超|长度|为空|必填)|release notes?.{0,30}(?:long|limit|missing)', '请检查各语言的更新说明是否填写完整、长度是否超限。'),
    (r'频率过高|请求过于频繁|rate.?limit.?exceeded|quota exceeded|too many requests|resource_exhausted', '请求过于频繁或已达到商店配额，请稍后重试，或联系管理员检查配额。'),
    (r'无权限|没有权限|权限不足|无权访问|未授权|permission denied|access denied|forbidden', '当前账号无权操作该应用，请联系管理员核对应用授权和操作权限。'),
    (r'timeout|timed out|超时', _TIMEOUT_HINT),
]

_FALLBACK_RULES = [
    (r'网络错误|网络连接失败|连接中断|connection(?:error| reset| aborted| refused)|sslerror|name resolution|network is unreachable|broken pipe|proxyerror', _NETWORK_HINT),
    (r'获取 token 失败|oauth 失败', _AUTH_HINT),
    (r'非\s*json', '商店返回了无法识别的内容，请检查网络并稍后重试。'),
    (r'oppo 提交被拒绝', '提交未通过平台校验，请到 OPPO 开放平台核对版本资料和当前审核状态。'),
    (r'cos 上传失败', '安装包上传到应用宝存储服务失败，请检查网络及上传授权后重试。'),
    (r'/update-file-info', '未能将安装包关联到版本，请在开发者后台检查已上传文件和版本状态。'),
    (r'上传(?:错误|失败)|文件上传失败', '安装包上传未完成，请在商店后台确认上传结果，并检查安装包和网络。'),
]

_STORE_HTTP = {
    '400': '商店未接受本次请求，请检查版本资料和发布设置。',
    '401': _AUTH_HINT,
    '403': '当前操作被商店拒绝，请联系管理员核对应用授权和操作权限。',
    '404': '未找到对应的应用或版本，请核对包名、版本和账号授权。',
    '408': _TIMEOUT_HINT,
    '409': '当前操作与商店后台状态冲突，请先确认版本和审核状态，避免重复提交。',
    '413': '文件超过商店允许的大小，请检查安装包大小。',
    '429': '商店请求过于频繁，请稍后重试。',
    '504': _TIMEOUT_HINT,
}


def _store_hint(platform, raw):
    text = raw[:65536].lower()
    status = re.search(r'\bhttp(?:error)?\s*[:=]?\s*([45]\d\d)\b', text)
    code = status.group(1) if status else ''
    if platform == 'google' and (code or '服务账号无权访问' in text):
        # 旧适配器在真实异常前附加了按状态码推测的权限提示，不能覆盖配额等具体原因。
        code = code or '403'
        text = text.replace('服务账号无权访问该应用，请到 play console 检查权限', '')
    # 先判断具体业务原因，再用传输状态兜底；上传失败等泛化描述留到最后。
    for rules in (_STORE_RULES[platform], _COMMON_RULES):
        for pattern, message in rules:
            if re.search(pattern, text):
                return message
    if platform == 'google' and code == '403':
        return _GOOGLE_PERMISSION
    if code in _STORE_HTTP:
        return _STORE_HTTP[code]
    if code.startswith('5'):
        return '商店服务暂时异常，请先确认后台操作结果，稍后再试。'
    for pattern, message in _FALLBACK_RULES:
        if re.search(pattern, text):
            return message
    return _UNKNOWN


def error_hint(platform, raw, state=''):
    """仅翻译已接入的平台；原始错误仍由任务记录保留。"""
    raw = str(raw or '')
    if platform == 'apple':
        return _apple(raw, state)
    if platform in ('huawei_android', 'huawei_harmony'):
        platform = 'huawei'
    if platform not in _STORE_RULES:
        return ''
    if raw == '已手动停止':
        return raw
    if platform == 'huawei' and raw.startswith(('Android 包: ', 'Harmony: ')):
        # 双端共用一个发布任务，不能将另一端已成功的信息丢掉。
        suffix = '（另一部分已提交成功，请勿重复提交）'
        partial = raw.endswith(suffix)
        if partial:
            raw = raw[:-len(suffix)]
        parts = re.split(r'；(?=(?:Android 包|Harmony): )', raw)
        lines = []
        for part in parts:
            label, _, detail = part.partition(': ')
            name = '安卓' if label == 'Android 包' else '鸿蒙'
            lines.append(name + '：' + _store_hint(platform, detail))
        if partial and len(parts) == 1:
            lines.append(('鸿蒙' if name == '安卓' else '安卓') + '已提交成功，请勿重复提交。')
        return '\n'.join(lines)
    return _store_hint(platform, raw)


def needs_version_state(raw):
    return 'HTTP 409' in raw and error_hint('apple', raw) == _CONFLICT


def failure_text(item):
    raw = item.get('error') or item.get('message') or '未成功'
    return item.get('hint') or error_hint(item.get('platform'), raw) or raw


def add_hints(task):
    """给 API 快照补充提示，兼容旧历史；不覆盖原始字段。"""
    for item in (task.get('errors') or []) + (task.get('results') or []):
        if not item.get('ok') and not item.get('hint'):
            hint = error_hint(item.get('platform'), item.get('error') or item.get('message'))
            if hint:
                item['hint'] = hint
    return task
