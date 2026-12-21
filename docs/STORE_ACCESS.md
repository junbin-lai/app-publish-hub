# 各平台接入清单（2026-08 实测）

> 各平台均有发布和查询适配器。下表描述接口及凭证要求，不表示所有分支都已在正式环境验证。

## Google Play

| 项目 | 说明 |
| --- | --- |
| API | androidpublisher v3（google-api-python-client） |
| 认证 | 服务账号 OAuth2（Google Cloud 创建服务账号并授予 Play Console 权限） |
| 凭证 | `google.service_account_json` |
| 发布 | ✅ 默认自动送审：status=completed + edits().commit()；脚本显式传 `auto_review=false` 才 status=draft + changesNotSentForReview=True 存草稿。若应用在 Play Console 开启了「更改自动送审」，Google 会拒绝该参数（400 `changesNotSentForReview must not be set`），此时自动去掉参数改为送审并在任务日志注明 |
| 查询 | ✅ 三态：live（completed）/ draft（未送审）/ reviewing（审核中） |

**注意**：应用若已是 AAB-only，传 APK 会报 `APKs are not allowed for this application`，必须传 AAB。

## Apple App Store

| 项目 | 说明 |
| --- | --- |
| 查询 | 优先 App Store Connect API：`GET /v1/apps/{数字ID}/appStoreVersions`（版本 + 审核状态）；未配密钥时回退 iTunes Lookup + apps.apple.com 页面（只能拿到线上版本） |
| 认证 | App Store Connect API：ES256 JWT（issuer_id + key_id + .p8），令牌有效期 20 分钟 |
| 凭证 | `apple.apps`：包名 → 数字 App ID（可选带该应用专属 `api_key`）；顶层 `apple.api_key` 为默认密钥，应用分属多个开发者账号时必须逐应用配置 |
| 拉构建 | ✅ `GET /v1/builds?filter[app]=<数字ID>&sort=-uploadedDate&include=preReleaseVersion`（返回商店版本号 + 构建号 + processingState） |
| 发布 | ✅ 选 TestFlight 已上传构建 → 创建 `appStoreVersions` → PATCH build 关联 → 写本地化更新说明 → 补齐年龄分级缺失项 → `reviewSubmissions` 提交审核（`PATCH submitted=true` 真正送审）；本地化必填字段（描述/关键词/支持网址）自动从最近历史版本继承，目标语言缺失时按「同语言 → 简繁互转 → en-US → 任意可用语言」兜底；年龄分级（`appInfos` → `ageRatingDeclarations`，注意是 App 级而非版本级）缺失的必填问题（如 Apple 新增的 `socialMedia`）提审前自动补安全默认值（否 / NONE，已有值不覆盖），避免 409 `ENTITY_STATE_INVALID`；若声明被 App 状态锁定（如已上架且无待处理版本）无法用 API 修改，发布会直接报错并提示去 ASC 网页「年龄分级」手动作答一次；复用 READY_FOR_REVIEW 提交单时报「与版本不属于同一 App」会自动换单重试一次（Apple 不允许删除异常提交单，避免其永久阻塞提审） |
| 前提 | Key 角色需 App Manager；构建需处理完成（`processingState=VALID`） |
| 状态映射 | `READY_FOR_SALE`→已上架；`READY_FOR_REVIEW`→待送审；`WAITING_FOR_REVIEW`→等待审核；`IN_REVIEW`→审核中；`PENDING_APPLE_RELEASE`/`PENDING_DEVELOPER_RELEASE`/`PROCESSING_FOR_APP_STORE`→待发布；`PREPARE_FOR_SUBMISSION`→草稿；`REJECTED`/`DEVELOPER_REJECTED`→已拒绝 |
| 立即发布 | ✅ 状态为 `PENDING_DEVELOPER_RELEASE` 时状态卡出现「立即发布」按钮，调用 `POST /v1/appStoreVersionReleaseRequests` 立即上架；`PENDING_APPLE_RELEASE` 由苹果自动发布，无按钮 |

## 小米应用商店

| 项目 | 说明 |
| --- | --- |
| 域名 | https://api.developer.xiaomi.com/devupload |
| 签名 | X509 公钥 RSA-1024 分段（PKCS1v1.5），证书 `public_key` 字段 |
| 接口 | /`dev/push`（发布，onlineTime 定时）、/`dev/query`（查询） |
| 凭证 | `email` / `password` / `public_key` |
| 定时 | ✅ `onlineTime`（毫秒时间戳） |

**注意**：小米查询不返回「审核中」版本（需后台人工看）；无提前发布接口。

## OPPO 软件商店

| 项目 | 说明 |
| --- | --- |
| 域名 | https://oop-openapi-cn.heytapmobi.com |
| 认证 | OAuth2 token（48h）+ HMAC-SHA256 签名 |
| 接口 | `/resource/v1/upload/get-upload-url` → 上传 → `/resource/v1/app/upd`（发布）→ `/resource/v1/app/info`（查询） |
| 凭证 | `client_id`（**19 位**）/ `client_secret` |
| 定时 | ✅ `online_type=2` + `sche_online_time`（"YYYY-MM-DD HH:MM:SS"） |

**亮点**：更新版本自动读 `app/info` 复用现网资料（图标/简介/截图 URL），无需重新上传。

## vivo 应用商店

| 项目 | 说明 |
| --- | --- |
| 域名 | https://developer-api.vivo.com.cn/router/rest |
| 签名 | HMAC-SHA256，参数 ASCII 排序 key=value& |
| 接口 | `app.upload.apk.app`（multipart 上传→serialnumber）/ `app.sync.update.app`（发布）/ `app.query.details`（查询） |
| 凭证 | `access_key` / `access_secret` |
| 定时 | ✅ `onlineType=2` + `scheOnlineTime`（"yyyy-MM-dd HH:mm:ss"） |

## 荣耀应用市场

| 项目 | 说明 |
| --- | --- |
| Token | POST https://iam.developer.honor.com/auth/token（client_credentials，form） |
| OpenAPI | https://appmarket-openapi-drcn.cloud.honor.com/openapi/v1/publish |
| 接口 | `get-app-id` / `get-app-detail` / `get-app-current-release` / `get-file-upload-url` / `file-upload` / `update-app-info` / `submit-audit` / `get-audit-result` |
| 凭证 | `client_id` / `client_secret`（账号级，可管理账号下所有应用） |
| 定时 | ✅ `releaseType=2` + `releaseTime`（submit-audit） |
| 查询 | `auditResult`：0 审核中 / 1 通过 / 2 不通过 / 4 编辑未提交 |

## 华为 AppGallery

| 项目 | 说明 |
| --- | --- |
| Token | POST https://connect-api.cloud.huawei.com/api/oauth2/v1/token（JSON body） |
| OpenAPI | https://connect-api.cloud.huawei.com/api/publish/v2（**Android**）/ v3（HarmonyOS 5+） |
| 接口 | `appid-list` / `app-info` / `upload-url`(authCode) / multipart 直传 / `app-file-info`(fileType=5 绑定) / `app-info`(newFeatures) / `app-submit` |
| Harmony 已有草稿 | `POST /api/publish/v3/version/brief-info/list` 查询发布版本及关联包，不是全部上传文件。`GET /api/publish/v3/app-info` 核对正式草稿；`GET /api/publish/v2/app-package-info` 可按已知 `packageId` 查询单包。 |
| Harmony 新包 | Jenkins / 本地签名 APP → `GET /api/publish/v2/upload-url/for-obs` → OBS PUT → `PUT /api/publish/v3/app-package-info`（`fileName` + `objectId`）→ `GET /api/publish/v3/package/compile/status` → 回读草稿。仅保存到此结束。 |
| Harmony 提审 | 核对 `versionId`、`packageId`、版本名和构建号后，`POST /api/publish/v3/app-submit` 提交当前绑定包（全网 `releaseType=1`、`releasePhase=0`，定时带 `releaseTime`）。不能靠传 `packageId` 切包。新包真实上传、绑定与送审尚待端到端验证。 |
| 凭证 | `client_id`（19 位 **API 客户端 project_client_id**）/ `client_secret` / `app_id`；Harmony 包名条目需加 `app_kind: "harmony"` |
| 定时 | ✅ `releaseTime`（提交用 "yyyy-MM-ddTHH:mm:ssZZ"，如 `2026-12-16T10:00:00+0800`；**接口返回的 releaseTime/updateTime 是不带时区的 UTC**） |
| 立即上架 | ✅ `PUT /api/publish/v2/on-shelf-time`（`changeType=2`，Android 与 HarmonyOS 共用，Harmony 传自己的 appId）；除该接口外 AGC 没有 v3 版本 |

**关键坑（必读）**：
- 必须使用 AGC 控制台 → 用户与访问 → API 凭证 创建的 **project_client_id 类型** API 客户端（19 位 client_id + 64 位 secret）
- 「常规」页的 OAuth2.0 client_id（= App ID）不能调发布 API（一律 403）
- 一个 API client 属于一个项目，只能管理该项目下应用；华为/荣耀/小米等**不同应用可各自建 client**
- 发布绑定文件用 fileType=5（APK）；上传地址接口为 `upload-url`（非 `for-obs`），返回 uploadUrl+authCode 后 multipart 直传
- `app-info.releaseTime` 是**当前已上架版本的上架时间**（文档：「应用存在上架版本时才有值」），不是待上架版本的预约时间；
  带 `versionId` 查待上架版本返回的也是同一个值。公开接口里没有任何地方能读到预约上架时间，
  看板因此只在它换算成北京时间后仍是未来时间时才当定时时间展示，否则「待发布」行只显示版本号
