# nyaliv3 贡献约定

先读 [README](README.md) 和[开发指南](docs/development.md)，检查 `git status -sb` 与相关差异。只改任务涉及的文件，保留已有工作。源码和中文文档使用 UTF-8，避免整文件改编码或换行符。

## 先找对修改入口

- Web 服务：`server/__main__.py` → `server/app.py` → `server/api.py`。本地模式免登录，不对外转发；`cwd` 不是沙箱。保留 Host、Origin、CSRF、认证和工具权限检查。
- 已保存对话：`server/runtime/manager.py` 调度，`server/engine.py` 执行，`server/conversations.py` 保存。改 NDJSON 事件时同时验证实时显示、回放、重连、取消和挂起恢复。不要把 `message.py` 的模型视图写回原文或把内部推理状态暴露给浏览器。
- 角色与工具：检查 `prompt/roles.json`、`prompt/role_tools.py`、`server/registry.py` 和 `tools/`。只读与并行安全是不同能力。需要确认的操作只在获准后执行，覆盖拒绝、取消与重复回答。
- 配置、角色和会话分开保存。保留历史引用的角色与模型 ID；涉及持久化时验证空库、旧库迁移和失败回滚。见[用户资产与迁移](docs/user-assets.md)。
- 模型连接：`model_sources.py` 管理连接与模型，`client.py` 发起推理请求。按实际连接使用 `model_proxy.py`，不改全局环境，不在指定代理失败时回退直连。检查标题、审批、媒体、OAuth 等独立调用路径。密钥、令牌和代理地址不能出现在公开响应、错误、日志或事件中。

## 前端沿用现有主题

- 从 `server/templates/index.html` 和相邻组件入手。沿用「云朵上的陪伴」设计，复用 `server/static/css/style.css` 的色板、卡片、圆角、阴影和现有控件，不为新页面另设视觉体系。不要用写死的浅色、字号或字体覆盖主题与用户排版。
- 使用原生 JS 和现有本地资源。`server/static/js/app.js` 编排，`js/wb/` 提供工作台组件，`js/personalization.js` 管理主题。保持脚本依赖顺序和 `mobile.css` 最后覆盖；静态文件变更时核对模板 `?v=`。
- 核对 classic、dark、neo、prism 和跟随系统；检查手机窄屏及桌面布局、键盘焦点、可访问名称、错误与禁用状态。不要只验收默认主题。

## 验证与发布

推荐 Python 3.12，虚拟环境内执行 `python -m pip install -r requirements-test.txt`。启动服务可能迁移数据；`create_app()` 不会自动隔离数据库。测试显式传入临时 Store、认证文件和资产目录，模拟上游；不要使用真实账号或生产库。

```sh
python -m pytest tests -q
node --test tests/test_cache_ui.cjs tests/test_role_ui.cjs
python tests/role_editor_browser.py
python tests/personalization_browser.py
```

浏览器用例需 Playwright Chromium。代理回归执行 `python -m pytest -q tests/test_model_proxy.py`，设置 `NYALI_PROXY_UI=1` 可同时验证离线浏览器交互。按改动选跑并报告跳过项。

- 公开仓只收可分发的源码、资源、测试和文档。不要导入其他工作区的历史或本地配置。不得提交数据库及旁文件、凭据、日志、记忆、个人字体、运行目录、用户资产或真实会话截图。示例用虚构数据。
- 接口变化更新 [服务说明](server/readme.md)，面向用户的变化更新[工作台手册](docs/workbench.md)；涉及备份时检查[运维说明](docs/operations.md)。遵守 `LICENSE`，新增随附资源核对授权并更新 `THIRD_PARTY_NOTICES.md`。
- 按路径暂存，检查 `git diff --cached`、`git diff --cached --check` 和 `python build_deploy.py --dry-run --verbose`。打包优先读取 Git 索引，确认新模块已纳入且不含私有文件。未经明确授权不要推送或改写历史。
