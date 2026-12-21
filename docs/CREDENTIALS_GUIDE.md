# 凭证配置指南（含多应用）

`config/credentials.json`（本地私有，gitignore 排除）集中存放各平台凭证。
**多应用**时用 `apps` 键按包名映射凭证（优先于顶层字段）。

## 为什么不同应用显示的平台不同？

Web 根据应用目录中的 `package_name` 匹配各商店 `apps` 下的条目。**配置了 `apps` 就按映射判断**；其他应用的凭证不会让本应用出现该按钮。部分适配器仍支持未定义 `apps` 时使用顶层凭证，多应用部署建议显式映射。配置是否完整不等于远端认证一定成功。

- `query_only` 应用不提供提审平台。Apple 可仅配置查询标识；发布还需要数字 App ID、issuer ID、key ID 和私钥路径。应用宝需要顶层账号密钥及对应的应用 ID。
- 鸿蒙单独匹配 `huawei_harmony_package`，凭证需含 `app_kind: "harmony"`、`app_id`、`client_id` 和 `client_secret`。同一应用的华为 Android 与鸿蒙共用一个华为勾选项，查询结果可拆成两张卡片。
- 新增平台后刷新页面。若没看到按钮，先查该包名的凭证及账号授权，而非 Jenkins 任务。提审和查询的「全选」仅操作各自可见的选项。

## Jenkins 只读构建来源（可选）

1. 让 Jenkins 为成功构建归档实际安装包，给发布中枢专用账号授予相应任务读取和归档下载权限，无需构建、管理或删除权限。优先使用 HTTPS；HTTP 不加密账号、令牌和文件。
2. 服务端首次配置时复制 [example.jenkins.json](../config/example.jenkins.json) 为 `config/jenkins.json`，**已有配置不要覆盖**。用 VS Code 等保存为 UTF-8 纯文本 JSON，不能是 RTF。可用 `APPSTORE_JENKINS_CONFIG` 指向独立配置路径。
3. 设置 `enabled: true`、`base_url`（Jenkins 根地址，不含 `/login`、`/job` 或查询参数）、`username`、`api_token`。令牌不应出现在前端、聊天或 Git；Unix 下执行 `chmod 600 config/jenkins.json`。自定义路径也要自行排除版本控制。
4. `jobs` 的键是应用目录 **id**，不是包名。每个 `apk` / `aab` / `app` 值填任务名，文件夹用 `目录/任务`；可共用任务，缺哪种归档就省略对应键。只配置实际使用的应用。Apple 仍走 TestFlight。
5. `build_limit` 默认 20，范围 1–100；在最近 100 次记录内按成功且有对应文件的构建编号计数。`timeout` 默认 30 秒，范围 1–120 秒。保存后刷新页面；修改环境变量须重启服务。

**排障**：没有 Jenkins 入口先查启用开关、配置格式和任务映射；有入口却没有版本，查任务名、成功记录和归档保留策略。401/403 检查服务账号权限；无法分段读取时可先按编号选择，再以完整包解析结果为准。未配置 Jenkins 不影响手动上传。

## 通用结构

```json
{
  "google":   { "service_account_json": "/path/to/service-account.json" },
  "apple":    { "country": "cn", "apps": { "com.android.pkg": "1234567890" } },
  "xiaomi":   { "apps": { "com.android.pkg": { "email": "", "password": "", "public_key": "" } } },
  "oppo":     { "apps": { "com.android.pkg": { "client_id": "", "client_secret": "" } } },
  "vivo":     { "apps": { "com.android.pkg": { "access_key": "", "access_secret": "" } } },
  "honor":    { "apps": { "com.android.pkg": { "client_id": "", "client_secret": "" } } },
  "huawei":   { "apps": { "com.android.pkg": { "client_id": "", "client_secret": "", "app_id": "" } } }
}
```

## 各平台详细说明

### Google Play

| 字段 | 说明 |
| --- | --- |
| `google.service_account_json` | Google Cloud Console 服务账号 JSON 文件路径 |

获取：Google Cloud → 创建服务账号并下载 JSON → Play Console → 用户和权限 → 邀请服务账号（授予发布权限）。

### Apple App Store（查询 + 发布）

| 字段 | 说明 |
| --- | --- |
| `apple.country` | 地区（默认 cn） |
| `apple.apps` | 安卓包名 → 数字 App ID（发布必须）或 bundleId（仅查询）；也可写成 `{"app_id": 数字ID, "api_key": {...}}` |
| `apple.api_key` | 可选，**默认密钥**；只有所有应用都属于同一个开发者账号时才配置 |
| `apple.apps.<包名>.api_key` | 该应用专属的 App Store Connect 密钥（issuer_id / key_id / private_key_path） |

**不同开发者账号的 Key 不能混用**：一个 `.p8` 只能访问它所属账号下的应用。
应用分散在多个账号时，请逐个应用配置 `apps.<包名>.api_key`，不要配顶层 `api_key`；
顶层 `api_key` 只在该应用没有单独配置时作为回退。

App Store 链接里的数字 ID：`https://apps.apple.com/cn/app/id1234567890` → `1234567890`。
只查询时用 bundleId（如 `com.example.app`）也可以；**发布必须配数字 ID 和该账号的 api_key**。

```text
"apple": {
  "country": "cn",
  "apps": {
    "com.kaidishi.lock": 1234567890,
    "com.motorola.security": {
      "app_id": 1234567890,
      "api_key": {
        "issuer_id": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx",
        "key_id": "EXAMPLEKEY",
        "private_key_path": "/Users/you/keys/app_stores/AuthKey_EXAMPLEKEY.p8"
      }
    }
  }
}
```

- `.p8` 只在创建 Key 时可下载一次，丢失需吊销重建
- Key 的角色需要 **App Manager**（或 Admin/Account Holder），否则拉构建会 403
- 发布走「选择 TestFlight 已上传构建 → 关联版本 → 提交审核」，本机不需要 ipa
- `apps` 里没有数字 ID 或没有可用密钥的应用，页面不会出现「Apple构建版本」区块

### 小米应用商店

```text
"xiaomi": {
  "apps": {
    "com.example.app": {
      "email": "账号邮箱",
      "password": "账号密码或私钥",
      "public_key": "/绝对路径/dev.api.public.cer"
    }
  }
}
```

- `public_key`：小米开放平台下载的 X509 公钥证书（.cer/.pem），用于 RSA 加密签名
- 不同账号对应不同证书/私钥，按包名分别配置

### OPPO 软件商店

```text
"oppo": { "apps": { "com.android.pkg": { "client_id": "19位", "client_secret": "..." } } }
```

- client_id 为 **19 位数字**（OPPO 开放平台 → 应用 → 密钥）
- 更新版本自动复用现有资料，无需重复传图标/截图

### vivo 应用商店

```text
"vivo": { "apps": { "com.android.pkg": { "access_key": "", "access_secret": "" } } }
```

- 开放平台申请 API 传包服务后获得 access_key/access_secret

### 荣耀应用市场

```text
"honor": { "apps": { "com.android.pkg": { "client_id": "", "client_secret": "" } } }
```

- 荣耀开发者服务平台 → 凭证（client_id / 密钥）

### 华为 AppGallery（重点注意）

```text
"huawei": {
  "apps": {
    "com.android.pkg": {
      "client_id": "19位API客户端ID（project_client_id 类型）",
      "client_secret": "64位十六进制密钥",
      "app_id": "应用数字ID"
    }
  }
}
```

**关键坑**：
- 必须使用 **API 客户端类型（project_client_id）** 凭证：在 AGC 控制台 → 用户与访问 → API 凭证 → 新建，生成 19 位 client_id + 64 位 secret
- **不要**使用「常规」页的 OAuth2.0 client_id（= App ID），那种凭证调发布 API 会 403
- 每个 client 归属于一个项目，只能管理该项目下应用；不同 app 可能需各自建 API 客户端
- 如果要同时管 Harmony 应用（包名与 Android 不同、app_id 不同），必须为 Harmony 包名**单独配一条**，
  并加上 `"app_kind": "harmony"`：否则版本拉取与提审会按 Android APK 流程处理，直接报错
- Harmony 条目里的 `client_id` / `client_secret` 也要写全（不会自动继承顶层配置）
- 同时要在 `apps/catalog.json` 对应应用里配置 `huawei_harmony_package`，版本下拉与提审都用这个包名匹配凭证

### 多应用示例（华为）

```text
"huawei": {
  "apps": {
    "com.example.app": { "client_id": "...1", "client_secret": "...", "app_id": "100000001" },
    "com.kaidishi.lock":       { "client_id": "...2", "client_secret": "...", "app_id": "1234567890" },
    "com.kaadas.lock":         { "client_id": "...3", "client_secret": "...", "app_id": "100000002", "app_kind": "harmony" }
  }
}
```

## 校验凭证

```bash
appstore validate --credentials config/credentials.json
```

所有平台凭证均可先 `--dry-run` 发布（仅校验本地字段，不发请求）。
