# App 发布中枢 · 使用手册（管理员版）

> 适用对象：部署与维护本平台的**管理员（owner）**——启动 App发布中枢、配置账号与权限、接入飞书机器人、排查问题
> 配套文档：`USER_GUIDE.md`（使用者视角：登录、发布、查询、FAQ，可直接发给同事）
> 访问地址：办公网内 `http://<部署机IP>:8090`（以实际部署为准，本机访问 `http://127.0.0.1:8090`）

App发布中枢是日常最直观的操作界面，支持选择应用、查看版本、勾选平台一键发布。日常操作说明见 `USER_GUIDE.md`，本手册聚焦**管理与配置**。

## 启动

`appstore` 命令装在项目 `.venv/bin/` 里，**不激活虚拟环境直接敲 `appstore` 会提示 command not found**。推荐用一键脚本（自动切到项目根目录，不依赖 PATH）：

```bash
./start-dashboard.sh          # 前台运行（Ctrl+C 停止，仅本机访问）
./start-dashboard.sh bg       # 后台运行（关终端不停，日志 tmpdoc/web-8090.log）
./start-dashboard.sh lan      # 局域网模式前台运行（绑 0.0.0.0，须先配置登录账号）
./start-dashboard.sh lanbg    # 局域网模式后台运行
./start-dashboard.sh stop     # 停止 App发布中枢
./start-dashboard.sh status   # 查看运行状态
```

或者直接调虚拟环境里的命令（效果等同）：

```bash
.venv/bin/appstore web --port 8090 --credentials config/credentials.json --catalog apps/catalog.json --board-config config/board.json
```

（也可先 `source .venv/bin/activate` 再敲 `appstore web ...`，用完 `deactivate` 退出虚拟环境）

**本地调试想临时不启动飞书机器人（同时也不要求登录）**：把 `--board-config` 指向一个不存在的精简配置即可，
例如 `--board-config /tmp/board.debug.json`。若想保留账号、只是不要机器人：复制 `config/board.json` 到
`tmpdoc/board.debug.json`（`tmpdoc/` 已 gitignore），删掉 `feishu` 整段后用该文件启动。改配置后需重启生效。

打开浏览器 → `http://127.0.0.1:8090`

## 登录与权限（config/board.json）

App发布中枢默认**无登录、仅本机 127.0.0.1 访问**（和以前一样，零配置可用）。配置 `config/board.json`（模板
`config/example.board.json`，已 gitignore 不入库）后开启**账号登录 + 三种角色 + 应用级授权**：

```json
{
  "users": [
    {"username": "laijunbin", "password": "改成你的密码", "role": "owner"},
    {"username": "xiaowang",  "password": "同事的密码",   "role": "publisher",
     "apps": ["kaadas-smart"]},
    {"username": "guest",     "password": "访客密码",     "role": "viewer"}
  ],
  "session_days": 14,
  "upload_concurrency": 2
}
```

**更新说明默认文案**（可选，`release_notes.defaults`）：配置后「更新说明」的三个语言 tab 会自动预填，
不配置则输入框留空。键统一写 `zh-CN` / `zh-TW` / `en-US`，提交时自动映射平台语言码
（Google 用 `zh-TW`，Apple 用 `zh-Hant`）：

```json
{
  "release_notes": {
    "defaults": {
      "zh-CN": "1. 修复已知问题，优化产品使用体验；",
      "zh-TW": "1. 修復已知問題並優化產品體驗；",
      "en-US": "1. Fix known issues and optimize product experience;"
    }
  }
}
```

| 角色 | 能做什么 |
| --- | --- |
| **owner** | 超级管理员：**全部应用** + 发布/上传/停止/清空历史 + 华为立即上线 / Google 全量发布 / Apple 立即发布 + 用户管理（增删改账号与授权） |
| **publisher** | 发布员：在被授权的应用内发布、上传安装包、停止任务、华为立即上线 / Google 全量发布 / Apple 立即发布、查询；**不能**管理用户、不能清空历史 |
| **viewer** | 只读：App发布中枢/版本/发布历史/分享图、查询状态、下载签名 APK；**发布类按钮全部禁用**（后端同样拦截） |

**应用级授权（apps）**：

- 只有 `owner` 恒为全部应用；`publisher` / `viewer` 的可见与可操作范围都受 `apps` 限制
- 不写 `apps` 键 = 全部应用（兼容旧配置）；`[]` = 无任何应用；列表 = 指定应用 id
- 被隐藏的应用不会出现在侧栏、任务列表、历史里；对未授权应用调用发布/查询/下载等接口一律拒绝并记审计 + 飞书安全告警
- 修改授权后该账号现有会话会被踢下线，需重新登录生效
- 旧配置里的 `role: "admin"` 会自动按 `publisher` 处理，无需手工迁移

日常改授权不用手工编辑文件：owner 登录后点顶部「用户管理」→ 编辑账号，勾选「授权应用」（勾「全部应用」含以后新增的应用；全不勾 = 无任何应用）；标题栏「添加账号」可新增账号。

**非 owner 改密**：publisher / viewer 登录后顶部按钮显示为「我的账号」，打开后只能看到自己那一行，
点「修改密码」输入新密码即可（角色、应用授权、删除按钮均不可见也不可用）。改密成功后当前会话立即失效，
需用新密码重新登录；接口层同样校验——非 owner 调 `/api/users/update` 时只能提交自己的密码，
带 `role` / `apps` 会被直接拒绝并记安全告警。

- 会话 Cookie 有效期默认 14 天（`session_days` 可调，1~90），访问自动续期；重启 App发布中枢后需重新登录。
- 不想在文件里放明文密码的，可以存 `"password_sha256": "<sha256(明文)>"`（有它时优先校验哈希）。
- 登录失败有 0.6s 延迟，增加暴力尝试成本；会话为 HttpOnly + SameSite=Lax Cookie，写接口额外做 Origin 同源校验。
- `users` 留空/文件不存在 = 鉴权关闭（本机直连模式，行为与旧版一致）。

### 登录/操作审计日志

账号的登录与敏感操作会追加记录到 `config/login_log.jsonl`（JSONL 一行一条，已 gitignore）：

- **记录内容**：登录成功/失败（错密码也记，能看出暴力尝试）、退出登录、发布应用（含应用/平台/版本/dry-run 标记）、上传安装包、修改应用配置、停止发布任务、清空发布历史、华为立即上线、账号增删改与应用授权变更；viewer 越权写操作、publisher 访问未授权应用、非 owner 清空历史等被拒操作也会记
- **安全告警**：账号/授权变更与越权尝试会同时发到 `feishu.security_chat_id`（owner 私聊），不进发布通知群
- **查看**：`cat config/login_log.jsonl`（或 `grep 失败 config/login_log.jsonl`、`grep 发布 config/login_log.jsonl`）
- 普通浏览/查询不记录，避免日志噪音；测试隔离可用环境变量 `APPSTORE_AUDIT_LOG` 指向临时文件

### 发布历史的安全保护

发布历史（`config/tasks_history.json`）清空前有**两道防护**：

1. **必须显式确认**：调 `POST /api/tasks/clear` 要带 `{"confirm": true}`，否则返回 400 不执行；且**仅 owner** 可调用（前端没有清空按钮，这个接口只给脚本用，多一步确认不影响日常）
2. **自动多份备份**：清空前写 `tasks_history.json.bak`（最近一次）+ `tasks_history.json.bak-YYYYmmdd-HHMMSS`（保留最近 5 份，多次清空不会覆盖上一次的备份）

**保留期**：发布历史**永久保留**，不按时间或条数自动淘汰（只会在每次任务结束时整体重写文件）。
安全审计日志（`login_log.jsonl`）同样永久保留；需要清理时只能由 owner 调清空接口（自动备份）。

**服务运行日志**：`tmpdoc/web-8090.log` 只保留最近 **60 天**——每次启动检查，超过 50MB 或 60 天未更新就归档为
`web-8090-YYYYmmdd-HHMMSS.log`，归档文件超过 60 天在下次启动时自动删除（`start-dashboard.sh` 的
`LOG_KEEP_DAYS` / `LOG_MAX_MB` 可调）。

**防误清护栏**：只有正常启动并加载过历史的服务进程才允许写历史文件；独立脚本若未先加载历史就调用写盘会被拒绝，
避免 2026-10-23 那次「外部验证脚本用空列表覆盖 84KB 历史」的事故重演。

万一误清，恢复办法是把备份条目和当前文件**按 id 合并**（不要直接覆盖，否则会丢掉清空后新产生的记录）：

```python
import json
cur = json.load(open("config/tasks_history.json"))
bak = json.load(open("config/tasks_history.json.bak"))
seen = {t.get("id") for t in cur}
merged = cur + [t for t in bak if t.get("id") not in seen]
merged.sort(key=lambda x: x.get("finished_at") or "", reverse=True)
json.dump(merged, open("config/tasks_history.json", "w"), ensure_ascii=False, indent=1)
```

（改完重启 App发布中枢生效；dry-run 校验任务不会进历史）

## 局域网访问（同事共用 App发布中枢）

1. 先按上一节配置好登录账号（**没有账号时局域网模式会拒绝启动**，这是故意的安全闸）。
2. 启动：`./start-dashboard.sh lan`（前台）或 `./start-dashboard.sh lanbg`（后台）。
3. 启动日志会打印本机局域网地址，例如：

   ```
   🖥  App发布中枢已启动（局域网模式，监听 0.0.0.0:8090）
      同网段访问: http://192.168.x.x:8090/
      App发布中枢配置: config/board.json（登录鉴权: 已开启）
      账号: laijunbin(owner), xiaowang(publisher), guest(viewer)
   ```

4. 同事用浏览器打开该地址 → 输入 viewer 账号 → 只能看和查询，不能发布；publisher 账号只能看到并发布被授权的应用。

注意事项：

- **首次局域网启动 macOS 会弹防火墙授权**（允许 python 接受传入连接），点「允许」。
- 局域网 IP 是 DHCP 分配的，路由器重启/换网可能变化；要固定可在路由器里给这台 Mac 绑定静态 IP。
- **不要把端口直接映射到公网**（路由器端口转发/DMZ）。App发布中枢走 HTTP 明文 + 会话 Cookie，公网暴露有被嗅探/劫持风险；
  确需外网访问请走 VPN（如 Tailscale/WireGuard）或带 HTTPS+鉴权的反向代理。

## 飞书群机器人（发布通知 + @查询）

> 可选功能：`board.json` 里没有 `feishu.app_id` / `feishu.app_secret`（或没有 feishu 段）时，
> 机器人长连接不会启动，控制台打印「飞书机器人: 未配置」，其余功能不受影响。

### 一、为什么是「自建应用机器人」而不是群 webhook 机器人

群里「添加机器人 → 自定义机器人」拿到的那种 webhook 机器人**只能往群里发文字/卡片**：
收不到 @消息（没法做「@机器人查状态」），也不能传图片（发图要先调开放平台接口拿 image_key，需要应用身份）。
所以这里用的是**企业自建应用 + 机器人能力**，配合**长连接**接收事件——不需要公网 IP、不需要端口映射，内网 Mac 直接可用。

### 二、创建步骤（一次性，约 10 分钟）

1. 打开 [飞书开放平台](https://open.feishu.cn/) → 开发者后台 → **创建企业自建应用**；
   应用名称填你想要的机器人名（如「App 发布助手」）、上传头像——**这就是群里显示的机器人名字/头像**。
2. 左侧「添加应用能力」→ 添加 **机器人**。
3. 左侧「权限管理」→ 开通以下权限（搜索后逐个开通）：
   - `im:message`（获取与发送单聊、群组消息）
   - `im:message.group_at_msg`（获取群组中所有 @机器人 的消息）
   - `im:resource`（上传图片或文件）
   （在「事件与回调」里订阅事件时，控制台也会提示所需权限，可一键开通。）
4. 左侧「事件与回调」→ 订阅方式选 **使用长连接接收事件** → 添加事件 **接收消息 im.message.receive_v1**。
5. 「凭证与基础信息」页复制 **App ID / App Secret**。
6. 「版本管理与发布」→ 创建版本 → 申请线上发布；可用范围按需（全员或指定同事）；管理员在飞书管理后台审核通过。
   > 机器人名字/头像以后想改：回「凭证与基础信息」改应用名称/头像，已发布的应用改完需要**发布一个新版本**才对全部人生效。
7. 把 App ID / App Secret 填进 `config/board.json`：

   ```text
   "feishu": {
     "app_id": "cli_xxxx",
     "app_secret": "xxxx",
     "notify_chat_id": "",
     "notify_on_publish": true
   }
   ```

8. 重启 App发布中枢（`./start-dashboard.sh stop` 再 `bg` / `lanbg`），日志出现「飞书机器人: 长连接启动中」即接入成功；
   App发布中枢顶栏也会显示「飞书已连接」。
9. 群设置 → 群机器人 → 添加机器人 → 选刚创建的应用机器人进群。
10. 在群里 **@机器人 发送「绑定通知群」** → 它回复确认，发布完成通知就会自动发到这个群
    （也可以手动把群的 `chat_id` 填进 `notify_chat_id`，两种方式等价）。

#### 应用专属通知群（可选）

除全局通知群外，还可以给单个应用配置专属通知群：某应用发布结束后，全局群和专属群**都会收到通知**（同一个群自动去重）。

- **配置入口**：App发布中枢 Web 页 → 应用详情 → 「通知」卡片 → 填入目标群的 `chat_id` 保存（即时生效，无需重启）；留空即清除，回退为只通知全局群
- **获取群 chat_id**：在目标群里 @机器人 发送「群号」，机器人会回复该群的会话 ID（`oc_` 开头；任何人都可以查，不要求配置人在群里）
- **典型用法**：全员群绑定为全局通知群（所有应用发布都通知），某项目群只为对应的应用配置专属群
- **存储位置**：`apps/catalog.json` 对应应用条目的 `notify_chat_id` 字段（也可直接改文件）

| 配置组合 | 通知行为 |
| --- | --- |
| 全局群 + 应用专属群 | 两个群都通知（同一群去重） |
| 仅全局群 | 只通知全局群 |
| 仅应用专属群 | 只通知专属群 |
| 都未配置 | 不通知 |

### 三、机器人用法（群成员）

| 指令 | 作用 |
| --- | --- |
| `@机器人 查询 <应用名>` | 查该应用各平台状态，回复**状态分享图**（同 App发布中枢「分享」那张） |
| `@机器人 查询 全部` | 逐个应用查询（较慢，每个应用查完即回图） |
| `@机器人 绑定通知群` | 把当前群设为发布完成通知群（写回 board.json，立即生效） |
| `@机器人 解绑通知群` | 取消通知群绑定 |
| `@机器人 群号` | 回复当前会话的 chat_id（用于配置应用专属通知群） |
| `@机器人`（或「帮助」） | 回复用法说明 + 可查询应用列表 |

应用名支持模糊匹配（中文名、英文名、应用 ID、包名都行，还能容错错别字如 `KKHOEM`→`KKhome`）；命中多个会列出来让你说得更具体。

**其他行为约定**：

- **回复会 @ 回提问的人**：群里谁 @机器人，机器人的每条回复（含查询结果）都会 @上他；结果消息用富文本把「@提问者 + 状态分享图」放在同一条里（飞书的图片消息本身带不了 @）。私聊则不带 @。
- **@所有人不触发**：消息里 @所有人（飞书标记 `@_all`）时机器人直接忽略，不会响应，避免群里发通知时误触发查询。
- **口语化指令**：`凯迪仕版本多少`、`帮我查一下 homeaccess`、`目前显示KKHOEM 版本` 这类都能识别。

### 四、发布完成通知长什么样

**默认通知范围**：正式发布且**勾选平台全部提审成功**、**部分平台失败**、**全部失败** 都会通知；
dry-run 校验、被手动停止、只存草稿等场景默认静默。判定口径：国内平台提交成功即提审；Google 默认自动送审，提交成功即算送审，
Google 仅存草稿（脚本显式传 `auto_review=false`）不算。独立的鸿蒙「仅保存草稿」任务直接跳过发布通知与飞书表格写入，不受 Google 的草稿通知选项控制。

以后想调整通知范围，改 `config/board.json` 的 `feishu.notify_on` 字段即可（改完重启）：

```text
"notify_on": {
  "all_success": true,      // 勾选平台全部提审成功（默认开启）
  "partial_success": true,  // 部分平台成功（其余失败/仅草稿，默认开启）
  "failed": true,           // 全部平台失败（默认开启）
  "killed": false,          // 被手动停止（默认关闭，手动停止不发通知）
  "draft_only": false       // 只存草稿未送审（脚本显式传 auto_review=false 时）
}
```

满足条件时，机器人往通知群发一张卡片：

- 标题：✅ 提审完成 / ⚠️ 部分平台提审失败 / ❌ 提审失败 / ⏹ 提审已手动停止 · 应用名 + 版本
  （版本按实际发布内容组合，各端都带端名：纯安卓 `Android 6.22.0`；仅鸿蒙 `鸿蒙 2.2.1`；仅 iOS `iOS 6.21.0`；
  多端同发时 `Android 6.22.0 + 鸿蒙 2.2.1 + iOS 6.21.0`，只发鸿蒙/苹果不会误显残留的安卓版本号）
- 字段：应用、平台、操作者（登录账号）、结束时间；**存在失败时字段名改为「成功平台（N）」**，并追加失败明细（最多 6 条，每条最多 500 字，超出部分提示查看发布历史）
- **状态分享图**：发布后自动查一次各平台状态，渲染与 App发布中枢同款的分享图嵌在卡片里
- **OPPO 状态同步**：OPPO 提交成功后，首次全平台查询结束再单独回查 OPPO，每 10 秒一次，最多额外等待 60 秒。查到本次版本审核中、待发布或已拒绝就提前发送。仅返回「已上架」时继续等待；超时后分享图标为「已提交」，附「状态同步中」或「状态待确认」，旧版在架信息单独保留。不改变提审结果。
- 「打开 App发布中枢」按钮：直接跳回 App发布中枢页面

机器人私聊也支持同样的指令（不用 @）。

### 五、发布历史自动写入飞书电子表格（可选）

发布完成后，除了群通知，还可以自动把该次发布追加到**飞书电子表格**（Excel 式，不是多维表格），
**每个应用一个工作表（标签页），表名与应用名一致**，方便直接在表格里看历史和做统计。

启用步骤（一次性）：

1. 在飞书新建一个**电子表格**，`config/board.json` 里填它的 wiki 链接末段即可（`?sheet=70aa40` 这类参数不用填）。
   **不需要手工建标签页**：App发布中枢启动时会按应用列表自动补齐同名工作表（已存在的跳过），首次写入自动补表头
2. 开放平台给应用开通权限：**`wiki:node:read`（知识库只读，用于解析 wiki 链接）+ `sheets:spreadsheet`（电子表格读写）**，
   开通后需**创建新版本并发布应用**让权限生效
3. 把应用（机器人）**添加为该电子表格的协作者**（表格右上角「分享」→ 添加协作者搜应用名，给「可编辑」）
   —— 没有协作者权限，接口通了也会被拒
4. `config/board.json` 的 feishu 段加 `"sheet"`，重启 App发布中枢生效

```text
"feishu": {
  ...,
  "sheet": {
    "wiki_token": "YOUR_WIKI_NODE_TOKEN",
    "sheets": {}   // 可选：{"kkhome": "70aa40"} 显式指定 app_id → 工作表 id，覆盖按名称自动匹配
  }
}
```

（也可以直接填电子表格 token：`"spreadsheet_token": "ARvT..."`，此时不依赖 `wiki:node:read`）

工作表匹配规则：忽略大小写、空格、括号、连字符，先精确再唯一包含——工作表「凯迪仕智能」能匹配应用
「凯迪仕智能 (Kaadas Smart)」；一个应用匹配到多个工作表时跳过并在日志提示（用 `sheets` 显式指定即可）。

写入的列固定为：`应用 / 版本 / 结果 / 成功平台 / 失败明细 / 操作者 / 结束时间`。

「版本」列按**提审成功的平台**组合各端版本号，格式与通知标题一致：
`Android 6.22.0 + 鸿蒙 2.2.1 + iOS 6.21.0`（只写实际提审成功的那几端；
某端失败则该端不写；旧历史记录无此结构时回落单一版本号）。

行为规则：dry-run 不写；工作表匹配不上自动跳过，日志有说明；写入失败不影响发布任务本身
（任务步骤区会显示「飞书电子表格: 已写入发布记录」或失败原因，明细见服务日志）。



## 界面布局

左侧栏：应用列表（按分类分组；正在发布的应用带「运行中」小角标；只显示当前账号被授权的应用）
右侧主区：

1. **顶部**：当前选中应用信息（名称 / 包名）；右上角「用户管理」（owner，可增删改账号与应用授权）/「我的账号」（其他角色，只能查看并修改自己的密码）
2. **自适应卡片**
   - **应用信息**：显示应用名称与包名。构建来源与版本在各行单独展示。
   - **构建产物**：国内 APK、Google AAB、鸿蒙 APP 独立切换 Jenkins / 本地上传；没配置任务时不显示 Jenkins。鸿蒙另有「华为草稿」；Apple 使用 TestFlight。
   - **App提审**：按本应用的凭证生成选项，不默认勾选。点击「提交」先核对来源、实际版本、各平台发布方式，再确认。
3. **App状态查询**：默认选中本应用可查的平台。勾选与提审互不影响，已上架、审核中、待发布和草稿分别展示。
4. **日志**：发布任务进度与结果（按应用独立；切回正在发布的应用会自动恢复其进度）

## 发布操作步骤

1. 左侧选择目标 App → 右侧加载应用信息
2. 从 Jenkins 选成功构建，或在「本地上传」点击「上传…」。Android 也支持输入服务端路径。核对包名和内部构建号；APK、AAB 版本不一致只提醒。导入后 APK/AAB 路径可保存到应用目录。
   - Jenkins 配置和授权见[凭证配置指南](CREDENTIALS_GUIDE.md)。列表先显示任务编号、时间和文件名，再分批读取归档中的版本清单。`#` 是任务编号，并非 `versionCode`。预览失败不等于文件不可下载，选中后仍要完整解析。
   - 上传或绑定时回收未引用的旧包。APK/AAB 保护期 15 分钟，受管理的鸿蒙临时 APP 保护期 24 小时；目录引用和运行中任务使用的路径不参与清理。文件过期请重选。
3. 只想准备鸿蒙包时点「仅保存草稿」，无需勾选平台；正式提审才继续下一步。
4. 确认：
   - **勾选发布平台**（可多选；配了 Apple 密钥的应用含 Apple，「全选」会一并勾上）
   - **更新说明**（三个语言 tab，已按 `release_notes.defaults` 预填，可手工修改）
   - **定时上线**（选时间；留空=立即上线。支持：小米/OPPO/vivo/荣耀/华为/腾讯应用宝；应用宝限提审 6 小时后、30 天内）
   - **轨道 / Google 发布方式**（仅勾选 Google Play 时显示；Google 提交后默认自动送审）
5. 点 **"提交"** → 二次确认弹窗（平台、轨道、发布方式、定时时间或立即发布）→ 点「确定」后后台异步执行；「取消」不提交
6. 右侧日志区显示每个平台的进度
7. 在「App状态查询」点 **"查询"** 刷新版本信息

### 平台多选注意

- Web 的「全选」只选本卡片可见平台；清空后点击提交或查询会提示重新选择，**不是全平台**。未配置平台不显示，无可选平台时显示空状态。只有查询配置的 Apple 可以出现在查询卡片而不在提审卡片。
- Apple 提审需要数字 App ID、完整 API 密钥配置和可用 TestFlight 构建。「全选」会包含可提审的 Apple，不能用选择构建代替勾选平台。
- 华为共用一个选项。Android、鸿蒙的查询卡片按各自包名配置拆分；只有鸿蒙凭证时不得混入 Android APK。
- 勾选多个平台时，各平台**并行**执行（不再串行等待）；但**安装包上传有全局并发上限**（见下节），超出的上传会排队
- 「查询」是**并发**执行的，总耗时约等于最慢的那个平台（不再是各平台相加）；
  苹果的商店页面版本按包名缓存 5 分钟，避免每次查询都抓一次大页面
- 荣耀、应用宝上传 APK 遇到连接中断/超时会**自动重试**（每次从头重传，最多 3 次，指数退避）；荣耀获取 token 也会重试 3 次（2s/4s 退避）
- Google Play 上传完成后**直接 commit**（不再空等 processing 轮询）；commit 遇到 Google 5xx 时退避重试 3 次（8s/16s），4xx 与超时不重试，避免无意义等待
- OPPO 提交后**不回查现网版本**：以接口 `errno=0` 返回为受理成功（实测后台生成审核记录有数分钟延迟，回查会把已受理的提交误判为失败）；`app/upd` 原始响应会写入服务日志，便于排查接口参数变更公告

### 华为鸿蒙：草稿与新包

配置 `apps/catalog.json` 的 `huawei_harmony_package`，并在 `huawei.apps` 对应包名下填写 `app_kind: "harmony"`、`app_id`、`client_id`、`client_secret`。Jenkins 的 `app` 任务按需另配。

| 来源 | 行为 |
| --- | --- |
| 华为草稿 | 仅展示已关联软件包的全网草稿。校验包 ID、版本 ID 和版本号后提交，不重新上传。不能从这里枚举所有未关联包。 |
| Jenkins / 本地上传 | 下载或导入已签名 Release `.app`，校验包名、模块、版本并计算 SHA-256。自动只读比对，再由操作者决定保存或送审。 |

**比对规则**：低于在架构建号、审核中、待上架或状态不一致时拦截。已验证的同文件同草稿关联可直接复用；仅版本相同不能证明文件相同，需明确选择沿用草稿还是重新上传。进程重启后不依赖旧的摘要记录。不同版本要确认覆盖；执行和绑定前再次核对，变化时中止。

**仅保存草稿是写操作**：只处理鸿蒙软件包，不设置定时、不更新文案、不送审、不连带其他平台。上传后绑定、轮询编译并回读正式草稿验包；有历史记录，跳过发布通知与飞书表格。超时或取消不保证回滚已完成的绑定，应先核对后台再重试。

**正式提审**：勾选华为。选 APK 和鸿蒙会依次处理 Android、鸿蒙；只发鸿蒙时不选 APK。新包核对完成后才调用 `app-submit`，有定时时间时传 `releaseTime`。若一端已成功，不要整单重发。

**验证边界**：已验证构建读取、导入、包内版本解析和华为只读比对；新包上传、绑定及提审经过模拟测试，未完成真实端到端验证。首次联调建议用授权测试应用，先核对草稿再决定是否正式送审。普通服务切换到 8099 端口不会自动变成只读预览。隔离预览必须另行禁用写接口、禁用飞书并隔离目录、历史、日志及构建文件。

### 苹果 App Store 发布（TestFlight 已上传构建）

本系统**不参与打包/上传 ipa**：ipa 由 Xcode / Transporter / CI 传到 App Store Connect，
这里只拉取已上传的构建并提交审核。

前提配置：

1. `config/credentials.json` 的 `apple.api_key` 配 `issuer_id` / `key_id` / `private_key_path`（`.p8` 绝对路径）
2. `apple.apps` 配该应用的数字 App ID（如 `1234567890`）；发布不能用 bundleId
3. API Key 角色为 **App Manager**，构建需处理完成（`processingState=VALID`）

发布行为：

- 「Apple构建版本」选中应用时自动调 `GET /v1/builds?filter[app]=<ID>` 拉取，列出 `版本号 (构建号)`，非 VALID 会标注状态；拉取失败才显示「重新拉取」
- 勾选 Apple 平台并选构建后，版本号自动取自该构建；**勾了 Apple 但不选构建会直接拦下**，下拉首项「不提交 Apple」= 本次跳过苹果
  （仅直接调 `/api/publish` 不传 `apple_build` 时，后端才会按 `version_name` 自动匹配构建）
- 提交时：创建/复用 `appStoreVersions` → 写发布方式 → 关联所选 build → 写入三语言更新说明 → `reviewSubmissions` 提交审核（`PATCH submitted=true` 真正进入审核队列）；本地化必填字段自动从最近历史版本继承（跨语言兜底）
- **Apple 发布方式**（在「App提审」卡片里，**勾选 Apple 平台后才显示**，和轨道 / Google 发布方式同款；三选一，提交时通过 `PATCH appStoreVersions` 的 `releaseType` 写入，不再沿用上一版在 App Store Connect 的设置）：

  | 选项 | 看板值 → 接口 `releaseType` | 效果 |
  |---|---|---|
  | 跟随「定时上线」时间（默认） | 选了时间 → `SCHEDULED` + `earliestReleaseDate`；没选 → `AFTER_APPROVAL` | 与其他平台同一时间上线 |
  | 立即上线 | `AFTER_APPROVAL` | 忽略「定时上线」时间，审核通过后立即上线 |
  | 手动发布 | `MANUAL` | 待开发者发布时可用状态卡「立即发布」或到 App Store Connect 发布 |

  > `releaseType` 的合法值只有 `MANUAL` / `AFTER_APPROVAL` / `SCHEDULED`。「审核通过后自动上线」在接口里叫 **`AFTER_APPROVAL`**；看板内部/接口参数里仍写作 `AUTOMATIC`，提交时由适配器翻译，直接写 `AUTOMATIC` 会被苹果拒（409 `ENTITY_ERROR.ATTRIBUTE.TYPE`）。

  确认弹窗始终单列 Apple 发布方式。仅选 Google 和/或 Apple 时隐藏统一发布时间；与国内平台混选时，其他平台的时间单列。
- 状态查询：配置密钥后走 `GET /v1/apps/{数字ID}/appStoreVersions`，返回版本与审核状态
  （`待送审` / `等待审核` / `审核中` / `审核通过，待发布` / `被拒绝`），在状态卡与分享图中和华为/Google 等平台同款展示；
  未配密钥时回退 iTunes Lookup + 页面解析，只能显示线上版本

### 多应用并行发布

多个应用可以**同时发布**，互不干扰：

- 每个应用有独立的发布任务与进度面板：切到别的应用继续发布不会打断正在跑的任务，切回来会**自动恢复**该应用的进度显示
- 侧栏每个正在发布的应用会显示「运行中」小角标，一眼看出谁在跑
- **同一个应用不允许并发发布**：已有运行中任务时再次发布会被拦下，并提示现有任务的详情
- 任务结束时，即使你正在看别的应用，日志区也会补一条「[应用名] 刚才的发布已结束」通知
- 权限隔离：publisher / viewer 只能看到自己被授权应用的运行状态与历史

**全局上传并发上限**（`board.json` 顶层，默认 2，可设 1~6，改完需重启）：

```text
"upload_concurrency": 2
```

多应用/多平台同时上传 200MB 级安装包会把上行带宽打满，导致 TLS 握手超时、连接重置等瞬时失败。
这个闸门是**进程级**的：所有任务、所有应用共享，超出的上传会排队等待（排队中的任务仍可被手动停止）。


### Google Play 状态口径（重要）

Google Play Developer API **没有审核状态字段**（track release 的 status 只有 draft / inProgress / halted / completed，
没有「审核中 / 待发布 / 被拒」）。因此 App发布中枢用 **Play 商店页面显示的版本号** 复核「已上架」，
其余状态按下面口径归类：

- 商店页面版本 == 提交版本 → 已上架
- 商店页面版本 < 提交版本（提交方式是「全量发布」，status=completed）→ 审核中（尚未在商店生效）
- 提交方式是「分阶段发布」（status=inProgress + 百万分之一）→ **待发布**（不是「审核中」）

### 为什么「分阶段发布中」显示成「待发布」

Google API 的 inProgress 既可能是「审核中」，也可能是「审核通过后按比例灰度中」，**两者无法区分**。
我们的分阶段发布比例是百万分之一，约等于没人收得到更新，语义上更接近「还没正式发布」，
所以统一显示为「待发布」，并在审核状态里写明「X 分阶段发布中（百万分之一，点「全量发布」正式上线）」。

这是一个有意的近似：**「待发布」阶段实际可能仍在审核、也可能已审核通过**；如果 Google 后续在 API 里
提供真实的「待发布」和「拒绝」字段，再把这里改成准确归类。当前被拒版本也无法可靠判断，
只能人工到 Play Console 查看。

**自管式发布（Managed Publishing）是 Play Console 里按应用开的全局开关**，不是发布接口能按次传的参数，
所以「一次分阶段、一次自管式」这种混用做不到。App发布中枢能按次选的是**发布方式**（都在标准 / 非自管式账户下）：

- **分阶段发布**：审核通过后先放百万分之一，再在 App发布中枢点「全量发布」→ 100%（发布表单「Google 发布方式」选「分阶段发布」）
- **全量发布**：审核通过后 Google 自动 100% 上线（选「全量发布」）

如果要 Play Console 意义上的自管式（审核通过后任何版本都不自动上架、必须去 Play Console 手动点发布），
去 Play Console 把该应用的「发布管理 → 自管式发布」打开，并把 credentials.json 的 google.managed_publishing 设为 true，
App发布中枢会在审核状态里提示「需在 Play Console 手动发布」。注意它是全局的：分阶段 / 全量都会变成手动发布。

### 小米应用商店状态口径（重要）

小米 dev/query 接口**同样没有审核状态字段**，只返回 packageInfo 里的两个版本号：

- versionName / versionCode：**最新（提审）版本**
- onlineVersionCode：**线上版本号**（商店已上架；接口不返回线上版本名）

App发布中枢用这两个版本号的大小关系推断状态：

- onlineVersionCode < versionCode → 审核中（提审版本还没上线）
- onlineVersionCode == versionCode → 已上架

这是一个有意的近似：**被拒时接口也不会告诉我们**，所以被拒版本会继续显示成「审核中」；
等小米后续开放审核状态/拒绝字段后再改成准确归类。审核中时「已上架版本」行为空，
线上版本号会补进审核状态备注里（例如「6.19.1 审核中（线上版本号 202605181）」）。

**提交前预检**：小米发布前会先查一次，若目标 versionCode 已在审核中或已上架，直接跳过并提示
「已在审核中 / 已在线上，无需重复提交」，不再白传一次大包、也不会记成失败。
但该查询接口**不一定能返回审核中的版本**（实测 6.20.0 审核中时接口仍只返回已上架的 6.19.5），
这种查不到的情况会照常提交；若小米仍拒绝，会返回：
`result=-31 当前状态不允许进行此操作,不满足应用更新条件`，多为同一版本已在审核中
（其他渠道或控制台已提交过），以小米开放平台后台状态为准。


## HTTP API

App发布中枢也提供 JSON API，供脚本/CI 集成。

### App状态查询

```http
POST /api/status
Content-Type: application/json

{"app_id": "example-app"}
```

`platform` 可传逗号分隔的已配置平台，省略或 `all` 表示本应用可查平台。显式空字符串或未配置的平台会被拒绝。返回示例：

```json
{
  "ok": true,
  "package": "com.example.app",
  "statuses": [
    {"platform": "google", "state": "published", "live_version_names": ["100 (1.0.0)"], "draft_version_names": ["101 (1.0.1)"], "reviewing_version_names": [], "review_message": "production:草稿未送审"},
    {"platform": "xiaomi", "state": "published", "live_version_names": ["4.6.0"]}
  ]
}
```

Apple 状态说明：应用配置了 API 密钥且 `apps` 里是数字 App ID 时，`state` 与
`reviewing_version_names` / `draft_version_names` / `audit_note` 由 App Store Connect 的
`appStoreVersions.appStoreState` 推导（`READY_FOR_SALE`→已上架、`WAITING_FOR_REVIEW`/`IN_REVIEW`→审核中、
`PENDING_*`→待发布、`PREPARE_FOR_SUBMISSION`→草稿、`REJECTED`→已拒绝）；
未配置密钥时回退网页解析，只有 `published` 与线上版本号。

已上架版本只取最新一条（Apple 会为每个历史上架版本保留 `READY_FOR_SALE` 记录）。当状态为
`PENDING_DEVELOPER_RELEASE`（审核通过、待开发者发布）时，状态卡会出现 **「立即发布」** 按钮，
点击后调用 `POST /api/release-now`（`platform=apple`），后端创建
`appStoreVersionReleaseRequests` 让该版本立即上架；`PENDING_APPLE_RELEASE` 由苹果自动发布，
不显示按钮。

华为状态说明：`huawei_android` / `huawei_harmony` 卡片在 `state=pending`（releaseState=3，
待上架/预约上架）时会出现 **「立即上线」** 按钮（owner / publisher），点击后调用
`POST /api/release-now`（`platform=huawei` 或 `huawei_harmony`），后端走
`PUT /api/publish/v2/on-shelf-time`（`changeType=2`）把预约上架改成审核通过立即上架；
HarmonyOS 用凭证里的 `app_id`（不走 Android 的 `appid-list`）。

华为立即上线、Apple 立即发布、Google 全量发布成功受理后，客户端只重查本次操作的平台，最多 6 次（依次等待 0、3、5、10、15、30 秒，另计接口耗时），其他卡片保持不变。同步期间不显示重复操作按钮。超时后手动查询；切换应用或主动查询会使旧响应失效。

**待发布版本单独成行**：状态卡与分享图都有「待发布」行，显示审核通过但还没上线的
那个版本（如鸿蒙 `已上架 2.2.1 / 待发布 2.3.0`），不再把已上架版本的上架时间当成
「定时」时间塞进审核备注。各平台同款问题一并改了（华为 Android/鸿蒙、荣耀、OPPO、
vivo、腾讯应用宝、Apple）；`StoreStatus.pending_version_names` /
`pending_release_time` 为对应字段，`/api/status` 原样返回。

**定时时间只显示拿得到的**：AGC `app-info.releaseTime` 文档写的是「上架时间」，返回
**不带时区的 UTC**（`yyyy-mm-dd hh:mm:ss`）；实测它等于当前已上架版本的上架时间，
**不是**待上架版本的预约时间（AGC 公开接口没有返回预约时间的地方）。所以华为只有
换算后仍是未来时间时才显示定时时间，否则「待发布」行只有版本号——真实预约时间
（如 2027-01-01 15:52）只能在 AGC 控制台看。荣耀/OPPO/vivo/应用宝的定时字段本身
就是预约时间，会显示成「2.3.0（定时 01-01 15:52）」；跨年时自动带年份。

### 发布

```http
POST /api/publish
Content-Type: application/json

{
  "app_id": "example-app",
  "platform": "xiaomi,oppo",
  "dry_run": false,
  "version_name": "1.0.1",
  "version_code": 101,
  "release_notes": "修复问题",
  "release_notes_l10n": {
    "zh-CN": "1. 修复已知问题，优化产品使用体验；",
    "zh-TW": "1. 修復已知問題並優化產品體驗；",
    "en-US": "1. Fix known issues and optimize product experience;"
  },
  "online_time": "2026-09-01T10:00"
}
```

- `platform`：逗号分隔，推荐显式列出。省略或 `all` 为本应用可提审平台（Apple 仅在传 `apple_build` 时加入）；显式空字符串或未配置的平台被拒绝。网页从不把空选转换成 `all`。
- `release_notes_l10n`：多语言更新说明，键用 `zh-CN` / `zh-TW` / `en-US`，提交时自动映射（Google `zh-TW`，Apple `zh-Hant`）
- `harmony_version`：原样使用已选正式草稿（含 `version_id`、`package_id`）或导入结果（含 `artifact_path`、`sha256`）。新包还须附 `harmony_plan` 和 `harmony_action`。不传则华为只发 Android。仅保存鸿蒙草稿请走独立接口，不要使用 `auto_review=false` 调用本接口。
- `apple_build`：苹果要提审的 TestFlight 构建（取自 `/api/apple/builds`，`{build_id, version_name, build_number}`）；不传则按 `version_name` 自动匹配构建
- `apple_release_type`：Apple 发布方式，`AUTOMATIC`（默认，审核通过立即上线，下发接口时翻译为 `AFTER_APPROVAL`）/ `SCHEDULED`（定时，需同时传 `online_time`）/ `MANUAL`（审核通过后手动发布）；不传时沿用上一版在 App Store Connect 的设置
- `online_time`：ISO 格式时间（`YYYY-MM-DDTHH:MM`），留空=立即
- 需要 `publisher` / `owner` 角色，且账号必须持有该 `app_id` 的授权；越权调用会记审计并触发飞书安全告警
- 同一应用已有运行中任务时返回 400，错误信息里带上现有任务 id / 操作者 / 开始时间；不同应用可同时发布

返回 `{"ok": true, "task_id": "xxx"}`，然后 GET `/api/tasks/<id>` 轮询进度。

### 获取发布任务进度

```http
GET /api/tasks/{task_id}
```

返回：

```json
{
  "status": "running",
  "progress": 45,
  "stage": "上传文件",
  "steps": ["...", "..."],
  "errors": []
}
```

### 获取应用列表

```http
GET /api/apps
```

每个可见应用包含 `query_platforms`、`publish_platforms`、`apple_ready`、`huawei_android_ready`、`harmony_ready`；有发布授权时还可包含 `jenkins_kinds`。下方 `/api/platforms` 是平台注册表，不表示每个应用都配置了所有平台。

### 获取平台列表

```http
GET /api/platforms
```

### 导入 Jenkins / 本地构建

以下操作需发布权限和应用授权。Jenkins 登录信息只在服务端保存。每次选择使用归档记录 ID，不接受客户端指定的下载 URL。

| 请求 | 输入与返回 |
| --- | --- |
| `GET /api/jenkins/builds?app_id=example-app&kind=apk` | `kind` 为 `apk`、`aab` 或 `app`。`builds[]` 含 `id`、`number`、`timestamp`（毫秒）、`job`、`file_name`。可重复传 `preview=<id>`，每批最多 5 个，成功时补充 `version_name`、`version_code`。 |
| `POST /api/jenkins/download` | JSON：`app_id`、`kind`、`id`。重新核对归档后下载到服务端，返回 `artifact` 及导入结果。 |
| `POST /api/build/upload?app_id=example-app` | multipart：`type` 与 `file`，扩展名须匹配。鸿蒙必须传应用 ID。两种来源单包上限 2 GiB。 |

导入结果含 `ok`、`type`、`name`、`path`；APK/AAB 另含 `meta`，鸿蒙另含 `harmony_version`。选包并不等于已上传至应用商店。

### 鸿蒙只读核对与仅保存草稿

1. `POST /api/harmony/plan`：JSON 传 `app_id` 和导入返回的 `harmony_version`。返回 `plan`，含当前草稿及在架构建号。`mode=choose` 须人工选择，`reuse` 沿用，`upload` 上传。确认时重新查询，不复用选包时的旧结果。
2. `POST /api/harmony/draft`：**真实写入**。传 `app_id`、`platform: "huawei"`、`auto_review: false`、`harmony_version`、完整的 `harmony_plan` 以及 `harmony_action`（`reuse` 或 `upload`）。不可混入 APK、AAB、Apple 构建或其他平台。返回 `task_id`，按任务接口轮询。`harmony_draft_only=true` 的成功任务并非送审成功。
3. 如需正式送审，重新核对后用 `/api/publish`，不要把草稿专用标记发到发布接口。

### 获取华为 Harmony 版本记录

```http
GET /api/harmony/versions?app_id=kaadas-smart
```

返回已创建的发布版本及其关联包（按 versionCode 倒序），不是官网软件包仓库。页面只选 `state=7`、`release_type=1` 且有 `package_id` 的正式草稿：

```json
{
  "ok": true,
  "package_name": "com.kaadas.lock",
  "versions": [
    {"version_name": "2.2.1", "version_code": 1000395, "build_version": "...",
     "version_id": "...", "package_id": "...", "state": 7, "release_type": 1, "update_time": 1700000000000}
  ]
}
```

要求：应用在 catalog 里配置了 `huawei_harmony_package`，且 `credentials.json` 中该 Harmony 包名的条目带 `app_kind: "harmony"`。

### 获取苹果可提审构建

```http
GET /api/apple/builds?app_id=kaadas-smart
```

从 App Store Connect 拉取 TestFlight 已上传构建（按上传时间倒序，已过期不返回）：

```json
{
  "ok": true,
  "package_name": "com.kaidishi.lock",
  "builds": [
    {"build_id": "abc-123", "version_name": "4.19.1", "build_number": "219",
     "processing_state": "VALID", "uploaded_date": "2026-11-01T09:12:33-07:00"}
  ]
}
```

要求：`apple.api_key` 已配置且该应用有数字 App ID；`processing_state` 非 `VALID` 的构建不能提交。

### 校验凭证

```http
POST /api/validate
```

### 列出目录可检测的构建文件

```http
POST /api/files
Content-Type: application/json

{"app_id": "example-app"}
```

### 发布任务列表

```http
GET /api/tasks            # {running: [...], history: [...]}（历史永久保留；接口最多返回最新 500 条）
GET /api/tasks?light=1    # 只返回 {running: [...]}，供前端侧栏「运行中」角标轻量轮询
```

按当前账号的应用授权过滤：未授权应用的任务不会出现在结果里。

### 登录 / 会话

```http
POST /api/login
Content-Type: application/json

{"username": "laijunbin", "password": "..."}
```

返回 `{"ok": true, "username": "...", "role": "owner", "apps": null}` 并设置会话 Cookie（`board_session`，HttpOnly）。
`apps` 为 `null` 表示全部应用（owner 恒为 null），数组表示授权范围。
开启鉴权后其余 API 未登录一律 401；viewer 调发布类接口、publisher 操作未授权应用返回 403。

```http
GET  /api/session    # 当前登录态 {authenticated, auth_enabled, username, role, apps}
POST /api/logout     # 退出登录
```

### 用户管理 / 我的账号

```http
GET  /api/users                 # [{username, role, apps}]（owner 全部；其他角色仅自己）
POST /api/users                 # {username, password, role, apps?} 新增（仅 owner）
POST /api/users/update          # {username, password?, role?, apps?} 修改（改密码/角色/授权会踢掉该账号会话）
                                # 非 owner 只能改自己的 password，传 role/apps 会被拒绝
POST /api/users/delete          # {"username": "..."} 删除（仅 owner）
```

`role` 取 `owner` / `publisher` / `viewer`；`apps` 传 `null` = 全部应用、`[]` = 无任何应用、数组 = 指定应用 id。

### 状态分享图（服务端渲染）

```http
GET /api/share-image?app_id=example-app
```

返回 PNG（与 App发布中枢「分享」按钮出的图同款设计）。会实时查询各平台状态（约 10-60 秒），
飞书机器人的通知图就是它出的；CI/脚本也可以直接取图。

### App发布中枢配置信息

```http
GET /api/config
```

返回凭证/目录路径、登录开关、当前用户角色与应用授权范围（`apps`）、飞书机器人连接状态。
