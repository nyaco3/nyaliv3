# 开发上手：跟踪一次 Web 对话

第一次改后端，建议先跟一条**已保存会话**的请求：浏览器提交操作，后台执行，浏览器订阅结果。这三件事有不同的生命周期。只想跑离线测试可直接看文末，不必配置 API Key 或启动服务。

## 1. 从入口找到代码

按[本地启动说明](../README.md)准备独立开发副本。运行 `python -m server` 会初始化或迁移本机数据；不要把生产数据库复制到测试目录。下面的路径相对仓库根目录。

```text
server/__main__.py  ->  server/app.py:create_app  ->  server/auth/http.py（请求检查）
                         |-- server/web.py  -> templates/、static/（均在 server/ 下）
                         `-- server/api.py  -> /api/chat、/api/answer、/api/conversations/...
                                  |
                                  v
server/scheduler.py  ->  server/runtime/manager.py:RunManager  -> 事件缓冲 -> NDJSON
                                  | worker
                                  v
server/registry.py + prompt/ -> server/engine.py:run_agent / resume_agent
                                  |-- message.py:MessageSeq -> client.py -> 模型源
                                  |-- tools/ -> 工具结果回写，或 server/pending.py 挂起
                                  `-- server/conversations.py -> server/db.py（SQLite 表）
```

[服务入口](../server/__main__.py)负责启动日志、准备用户资产、绑定进程默认依赖并启动调度器。[应用工厂](../server/app.py)可单独注入依赖：直接调用 `create_app()` 不走资产迁移，默认不启动调度器，但仍创建 `RunManager`，提交任务后可启动 worker。**不传 Store 并不等于使用内存测试库。**

## 2. 在浏览器里跟一条请求

本地模式下，在网页添加测试模型，打开开发者工具的「网络」面板。选一个空的临时工作目录，新建对话并发送不含敏感信息的短句。真实请求可能计费。下面只列请求体，示例 ID 和版本都要换成实际值。

1. `GET /api/roles` 取 `roles` 的键；`GET /api/models` 取 `models[].id`（本地 ID，不是 `api_model`）。若列表为空，先检查模型源配置。
2. `POST /api/conversations` 创建会话。示例省略 `cwd`，对该默认角色会回退到服务进程当前目录；调试工具时请显式选择测试目录。

   ```json
   {"role":"nyaliv3_code","model":"demo-model"}
   ```

3. 读取响应的 `conversation.id` 和 `conversation.history_revision`，用它们构造 `POST /api/chat`。每次新操作生成新的 `client_turn_id`，不要把客户端历史作为 `messages` 传回。

   ```json
   {
     "conversation_id": "demo-conversation",
     "operation": "append",
     "expected_history_revision": 0,
     "client_turn_id": "demo-turn-1",
     "model": "demo-model",
     "content": "请用 simple_question 询问我希望使用哪种输出格式。",
     "follow": true
   }
   ```

在 [api.py](../server/api.py) 从 `chat` 跟到 `_chat_saved`：提交时校验历史版本和目标消息，worker 持有会话执行锁时再加载历史。`_chat_events` 调用 `prepare_prompt`，构造 system 和 `MessageSeq`，修复中断遗留的未配对工具调用，再交给 [run_agent](../server/engine.py)。不带 `conversation_id` 的临时请求走另一条分支，不能用它验证会话持久化。

## 3. 读流、回答和重连

先检查 HTTP 状态码。成功的对话响应为 `application/x-ndjson`：增量解码 UTF-8，按换行拆分完整 JSON 对象，保留末尾残行。一个网络分块不一定是一行。对照 [app.js](../server/static/js/app.js) 的 `consumeEvents`、`dispatchRunEvent`、`attachRun` 和 `followRun` 调试。

一次提问和回答的典型事件顺序（仅列关键事件）：

```text
POST /api/chat    -> run_start -> ... -> question -> run_wait
POST /api/answer  -> 202（stream: false）
原订阅继续收到    -> run_start -> question_answered -> ... -> run_end
```

- **模型轮与用户回合不同。** `finish.content = "tool_calls"` 表示模型请求调用工具。服务端执行并写回结果，再请求模型；不要在客户端重跑工具。并发结果按 `tool_call_id` 匹配，不按到达顺序匹配。`follow: true` 时看当前 `root_run_id` 的 `run_end` 判断回合结束，同时处理流内 `error`，不能只看 HTTP 200。
- **等待输入不是失败。** 提问工具会产生 `question`，确认类工具会产生 `confirm`。带 `auto` 的确认已有策略结论，不回答。真正挂起时，`run_wait.pending` 给出当前卡片，后台释放执行线程，原订阅仍可继续。用卡片的 `id`（不是 `tool_call_id`）向 `POST /api/answer` 投递，例如：

  ```json
  {"question_id":"demo-question","answer":"表格","stream":false}
  ```

  `202` 只表示已接收；继续读原流，不要再开第二条渲染流。确认卡回答 `允许` 或 `拒绝`；若 `tool` 是 `__model_retry__`，只选本次 `retry_actions[].value`。后台恢复会有新的 `run_id`，仍属于同一根回合。未使用 `follow` 时，原流在挂起处结束，回答时省略 `stream` 即可读取恢复流。
- **不要因断线重发提问。** 重新打开会话先查 `GET /api/conversations/<id>/run?replay=1`。有 `run.recovery` 时，用 `messages` 和 `events` 重建，再从 `/api/conversations/<id>/events?since=<cursor>` 续订；只让当前 `run.pending` 可交互。收到 `reset` 时重新取快照；没有活跃回合则从 `/api/conversations/<id>/history` 对齐已保存消息。主动停止用 `POST /api/conversations/<id>/cancel`，关闭页面不是取消。

排查重复提交时，先区分三种标识：

| 标识 | 用途 | 常见处理 |
| --- | --- | --- |
| `history_revision` | 数据库中会话消息的版本 | `409 history_conflict`：保留草稿，刷新历史后重新定位，不盲重发 |
| `client_turn_id` | 当前内存根回合的操作去重键 | 仅在重试同一提交时复用；`409 run_busy` 先查 `/run`，不要换 ID 重发 |
| `seq` | 会话事件游标，不是消息位置 | 用已消费的最大事件序号补播；不能拿它当 `message_index` 或历史版本 |

[PendingQuestionStore](../server/pending.py) 只在进程内保存检查点。恢复时先 `claim` 独占，准备失败可 `release`，正常执行工具或模型前 `commit` 消费。重复或失效的回答可能返回 409。事件缓冲、活跃 Run 和普通挂起问题不跨进程共享，重启后不能仅凭 SQLite 恢复待答操作。

## 4. 按改动找入口

| 要改什么 | 先看哪里 | 容易漏掉的边界 |
| --- | --- | --- |
| 新增角色或修改默认能力 | [roles.json](../prompt/roles.json)、[registry.py](../server/registry.py)、[ScenarioPrompt](../prompt/base_prompt.py) | 实例覆盖可能遮住默认值。角色 key 被历史引用，改展示名不要换 key；归档与退役不同。 |
| 新增工具 | [Tool](../tools/base_tool.py)、[固定工具目录](../prompt/role_tools.py)、[提问工具](../tools/question_tools.py) | 实现 `name`、`description`、`parameters` 和执行逻辑；注册工具 ID 后还要让目标角色选用。不要把每次调用的可变状态放在共享工具实例上。 |
| 修改模型协议或历史 | [model_sources.py](../model_sources.py)、[client.py](../client.py)、[message.py](../message.py)、[conversations.py](../server/conversations.py) | 区分存储原文、`to_model_list()` 模型视图与公开历史。不要把内部 `response_items` 暴露给浏览器，也不要将折叠视图存回原文。 |
| 新增事件或后台动作 | [引擎](../server/engine.py)、[RunManager](../server/runtime/manager.py)、[前端](../server/static/js/app.js) | 同时检查实时显示、快照回放、重新订阅和取消；子代理事件还要核对来源。 |

`read_only` 和 `parallel_safe` 均默认为 `False`：前者决定能否交给只读子代理，后者决定能否并发，两者不等价。Web 中不能用 `input()` 等待用户。需要确认的工具同时开启 `web_interactive`、`confirm_interactive`，在 `resume_execute` 中仅明确获准才执行副作用。改动时覆盖拒绝、重复回答、取消和恢复前被禁用的情况。

## 5. 权限和数据边界

- **访问服务**：本地模式免登录，不要对外转发。两种模式都检查 Host；浏览器写请求需要匹配的 Origin、CSRF Cookie 和 `X-CSRF-Token`（从 `GET /api/auth/status` 取得 `csrf_token`）。原生客户端使用 `X-Nyaliv3-Client: native`，不混用 Cookie、Origin 或 `Sec-Fetch-*`；认证模式还需登录后的 Bearer 会话。详见[认证核心](../server/auth/README.md)。
- **执行工具**：`cwd` 是默认工作目录，不是沙箱。工具使用服务进程权限；只给开发实例必需的文件和网络访问权。角色和模型决定工具可见性，[会话禁用列表](../server/tool_policy.py)在执行时拦截，确认类工具另受[权限设置](../server/settings.py)影响，并非所有写入都会弹窗。
- **保存与外发**：`server/conversations.db` 保存会话及本机权限等状态，`server/model_sources.db` 包含连接凭据；Web 启动使用的 `user-assets/` 与 `.user-assets-state/` 见[用户资产与迁移](user-assets.md)。附件和部分超长结果还会落到工作目录的数据子目录（默认 `.nyaliv3/`）。不要提交数据库、凭据、运行目录或原始调试流。模型、标题生成和审批请求可能把输入或工具参数发往不同的提供商；仅使用可分享的测试数据。

## 6. 验证改动

在仓库根目录、已激活的虚拟环境中，按范围选择：

```sh
python -m pip install -r requirements-test.txt
# 引擎与运行时的离线回归
python -m pytest -q tests/test_engine_logging.py tests/test_runtime_logging.py
# 角色、文件设置与资产迁移
python -m pytest -q tests/test_role_settings.py tests/test_role_cards.py tests/test_file_settings.py tests/test_asset_migration.py
# Python 测试目录与 Node.js 界面测试
python -m pytest tests -q
node --test tests/test_cache_ui.cjs tests/test_role_ui.cjs
# 首次安装 Chromium 需要联网，以下两个页面用合成数据离线验收
python -m playwright install chromium
python tests/role_editor_browser.py
python tests/personalization_browser.py
```

Node.js 只用于这里的前端测试，日常运行 Web 工作台不需要先运行 npm 或构建前端。离线浏览器用例验证交互和布局，不等于真实模型、认证或公网部署验收。

写新测试时，参考[角色 API 测试](../tests/test_role_settings.py)把会话、设置、模型库和认证状态放到 `tmp_path`；需要文件角色库时另传临时 `asset_root`。模拟模型流时替换引擎实际引用的 `server.engine.stream_completions`，见[离线引擎测试](../tests/test_engine_logging.py)。应用级测试还要隔离标题生成等独立请求，并在结束时清理自己创建的 worker。

手工回归建议：在 `run_wait` 时刷新页面，确认仍可回答、回答后结果只展示一次，再核对历史版本；另开一轮验证取消。接口细节见[服务说明](../server/readme.md)，按 `root_run_id` 排查跨挂起日志见[运行日志说明](observability.md)。
