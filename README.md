# nyaliv3

本地优先的 Web Agent 工作台。通过浏览器管理模型、切换角色、查看流式回复，并在确认后让 Agent 操作文件、运行命令或使用浏览器。

## 本地启动

在项目根目录创建并激活 Python 虚拟环境，然后运行：

```sh
python -m pip install -r requirements.txt
python -m server --mode local --port 5002
```

访问 <http://127.0.0.1:5002>，在设置中添加模型源并选择模型。Windows 的 `run.bat` 默认使用 5001 端口。可选浏览器能力另见 `requirements-browser.txt`。

本地模式免认证，不要将其转发到公网。远程部署请使用认证模式和 HTTPS，参阅[服务说明](server/readme.md)。Agent 以服务进程的权限运行；请选择可信工作目录，审阅每次授权。模型请求可能将对话和工具返回内容发送至所选提供商。

## 用户资产

- `user-assets/config/` 保存个性化、高亮方案和子代理配置。
- `user-assets/roles/` 保存角色定义。`.nyrole` 支持预览和导入；分享前检查提示词中的私人信息。
- 会话和本机权限保存在 SQLite。备份时请同时保留用户资产、迁移状态和数据库一致性快照，不要将运行目录提交到 Git。

详见[用户资产与迁移](docs/user-assets.md)。

## 开发验证

```sh
python -m pip install -r requirements-test.txt
python -m pytest tests -q
node --test tests/test_cache_ui.cjs tests/test_role_ui.cjs
```

## 许可

Copyright (c) 2026 nyaco3

本项目自有程序代码采用 **GNU Affero General Public License version 3 only**（`AGPL-3.0-only`），不含后续版本选项，不提供担保。完整条款见 [LICENSE](LICENSE)。修改本程序后通过网络提供交互服务，请按第 13 条显著提供免费获取该修改版对应源码的途径。

第三方组件及素材不因本声明改变许可，详见[第三方声明](THIRD_PARTY_NOTICES.md)。
