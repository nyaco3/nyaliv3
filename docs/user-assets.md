# 用户资产 v1（显式启用，尚无自动迁移）

默认 `SettingsStore()` 保持 SQLite。测试或嵌入时显式传入 `SettingsStore(path=临时数据库路径, asset_root=独立资产目录)`，将同一个 store 传给 `default_registry(store)` 和应用的 `settings_store`；使用应用工厂时不传自定义 registry 即可自动绑定。隔离应用还须注入独立会话库和模型库。目录参数不是环境变量或 CLI 开关。不要在生产库上直接切换：缺少文件时使用出厂值，不回读旧设置。旧权限策略、其他 KV 仍由 SQLite 管理，角色须通过 registry 读写，不通过通用 KV 接口。

## 本地布局

- `config/personalization.json`、`config/highlight.json`、`config/subagents.json`：UTF-8，`{"version":1,"data":{...}}`。data 分别为设置字段、`{"rules":[]}`、`{"models":[]}`。模型引用需与目标机器匹配，勿分享私人路径或凭据。
- `roles/<key>/`：`role.json` 与下列六个 Markdown 文件。清单另含本地 `key`、`archived` 和 `sections`（覆盖的段名）；预置角色仅存差异。保持目录名和 ID 不变，避免断开会话引用。不要将分享包直接解压到此处。
- `.assets.lock` 是本地协作锁，运行时不要删除。请使用专属可信目录；手工修改前停写。单个损坏角色会阻止角色库加载，应从备份恢复。配置读取异常可能回退默认值，写入会拒绝覆盖损坏配置。多文件不是一个跨库事务。

## 分享卡 `.nyrole`

设置 → 角色管理。导出的是已保存的有效角色，不包含会话、权限策略或本地 ID。提示词本身可能含私人信息，分享前请检查。导入预览时请核对工具及全部提示词；确认总是新建，不替换旧角色，也不改变宿主的工具审批策略。

ZIP ≤ 1 MiB，根目录仅七个文件，UTF-8，不支持加密、分卷、链接、嵌套目录或可执行附件。`role.json`（≤64 KiB）字段为 `version`（整数 1）、`display_name`、`description`、`tools`（已知工具 ID 列表）、`flags`（全部已知开关的布尔值）。`self_identity.md`、`capability.md`、`behavior.md`、`chat_rules.md`、`boundaries.md`、`output_format.md` 每段 ≤24000 字符且 ≤96000 字节。以导出包为编辑模板。

## HTTP

沿用设置接口认证。`GET /api/settings/roles` 返回 `cards_enabled: true` 才展示入口。关闭时新接口返回 404。

- `GET /api/settings/roles/<key>/export` → `{"card":"<Base64>"}`。
- `POST /api/settings/role-cards/preview`，JSON `{"card":"<Base64>"}` → `{"role":{...}}`，不创建角色。
- `POST /api/settings/role-cards/import`，同一请求体，重新校验 → 201 `{"key":"custom_..."}`。预览是 UI 流程而非服务端授权令牌；导入不是幂等操作，超时先核对角色列表。

## 切换边界

P4 前只在临时目录演练。正式切换必须先停止写入、备份最新 SQLite 和资产目录、保留原角色 ID 迁移并验证，再从外部启动新进程。对比旧会话、归档、设置和权限后才能开放写入。Git 标签不包含数据库或资产文件；切换后新增数据不会自动反向同步。
