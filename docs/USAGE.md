# 使用手册（简明）

完整文档入口：
- [README](../README.md) — 总览与快速开始
- [CREDENTIALS_GUIDE.md](CREDENTIALS_GUIDE.md) — 凭证配置（含多应用）
- [CLI_REFERENCE.md](CLI_REFERENCE.md) — 命令行全部参数
- [USER_GUIDE.md](USER_GUIDE.md) — App 发布中枢 · 用户操作说明（使用者视角，可直接发给同事）
- [WEB_GUIDE.md](WEB_GUIDE.md) — App 发布中枢 · 使用手册（管理员版：部署配置 + HTTP API）
- [STORE_ACCESS.md](STORE_ACCESS.md) — 各平台接口清单

## 网页操作速查

1. 选择应用。提审和查询只列该应用已配置的平台；提审默认不选，查询默认全选。清空后不会执行任何平台操作。
2. 国内选 APK，Google 选 AAB。各自可选 Jenkins 或本地上传；没有 Jenkins 时直接上传。核对实际版本、Build 号和渠道，别把 `#任务编号` 当作包内版本号。
3. 鸿蒙可选华为已关联草稿、Jenkins 或本地签名 APP；Apple 选 TestFlight。只发鸿蒙时勾华为、不选 APK。**仅保存草稿**是独立的真实写入，不是演练，也不会提交其他平台。
4. 点击「提交」，检查弹窗内的构建来源和各平台发布方式后再确认。状态卡执行立即上线或全量发布后会自动复查，未同步时先查询，不要重复发布。

## 最常用命令

```bash
# 启动 App发布中枢
appstore web --port 8090 --credentials config/credentials.json --catalog apps/catalog.json

# 发布（--platform 每次只接受一个平台；多平台需逐平台执行，或用 --all）
appstore publish --app example-app --platform xiaomi --credentials config/credentials.json

# 查询
appstore status --app example-app --credentials config/credentials.json
```
