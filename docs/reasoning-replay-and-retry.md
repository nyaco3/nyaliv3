# 推理状态兼容组与模型故障人工恢复

## 行为约定

同一代理地址、凭据或 `/responses` 协议不代表加密推理兼容。默认只在同一模型、同一连接版本内尝试复用 Responses 原始输出。普通历史正文、完整工具调用与工具结果始终保留。

### 模型设置

每模型增加可选字段 `reasoning_compatibility_group`：

- 默认空字符串：仅本地模型 ID 与真实上游模型名都相同才允许尝试复用。所有留空模型**不是同一个组**。
- 显式非空同名组：仅同一连接源及同一连接版本内，允许不同模型尝试复用；不是兼容保证。
- 不跨连接源复用，即使组名相同。
- 支持中文，trim 后最多 64 字符，拒绝非字符串及控制字符。
- 不按 `claude`、`gpt` 等名字猜测兼容性。

连接的有效 endpoint、协议或凭据改变时轮换内部 `reasoning_revision`；仅修改连接名称、模型定价等不轮换。公开接口不返回该内部版本。每条生成消息的 `response_origin` 保存当时的来源快照，不包含、也不散列 API Key；之后改组不会重新解释旧消息来源。

旧消息没有来源信息时，保留原始数据，但发送时从 `content + tool_calls` 重建。新来源快照与 `response_items` 仅服务端流转；客户端提交的同名字段不被信任，历史匹配时只回填库内值。

## 失败不再等于任务终结

现有自动重试分类和有限次数保留。模型请求自动重试耗尽，或模型服务返回 400 等不适合自动重试的错误后，主代理、work/read/fork 子代理进入人工挂起。程序、记账、持久化错误不被伪装成可重发模型请求。

普通 `question` 事件携带 `tool: "__model_retry__"` 和 `retry_actions`：

| action.value | 操作 |
| --- | --- |
| `retry` | 开启新一批有限次数的自动重试；再次耗尽则再次挂起 |
| `retry_without_reasoning` | 当前主/子 seq 后续请求不回放旧内部状态，再重试；仅存在内部状态且尚未禁用时提供 |
| `stop` | 保存进展并停止整个根回合，包括正在等待的子任务；不再继续父代理 |

接口继续复用既有回答格式，不增加新的必需请求字段：

```http
POST /api/answer
Content-Type: application/json
```

```json
{"question_id":"当前 qid","answer":"retry_without_reasoning","stream":false}
```

服务端只接受当前卡片列出的操作。重复回答、过期 qid、取消后重答、恢复中的重复提交不能产生第二次执行。

### 手动降级的精确含义

- 不匹配供应商 400 文案，不自动判定“密文失效”。旧 `unmetered_context` 自动删除推理状态并重发的逻辑已移除。
- 不删除数据库密文，不改可见正文、可见推理或工具结果，不关闭新请求的 thinking，也不自动更换缓存亲和键。
- 降级作用于当前执行序列及其挂起恢复；子代理的选择不改父代理或并行兄弟的请求策略。
- 完整工具调用按原 `call_id` 重建，与后续 `function_call_output` 保持配对；不执行半截调用。
- 已输出部分正文的重试使用新请求续写，而不是供应商断点续传。续写后不把仅含末次后缀的原始 items 当成整条消息回放，后续请求使用完整累计正文和工具调用重建。
- 再请求可能再次计费；失败/取消且拿不到 usage 时按可观测请求情况记录未知用量，不假定免费。

## 挂起与并发

- 挂起保存数据检查点，结束生成器并释放 worker，不长期占线程等待用户。
- 保留逻辑轮、部分正文、子任务 ID、累计事件及计费；已完成工具不重跑。
- 并行组保存已完成 stage、挂起子任务和未启动项；先让已启动兄弟完成或挂起，再依次开放当前可处理的问题，不相互覆盖 qid。
- 检查点采用 claim/commit/release：角色、模型或 Prompt 准备失败及取消保存失败时保留原 qid；进入执行后不会重新开放旧检查点而重放工具。
- 前端支持同 qid 重新发布、迟到 POST 响应竞态、刷新重建，并只启用当前 pending 卡。
- 支持旧入口中有真实 pending、但没有现存 Run 的受控恢复；不放宽已有 Run 的 waiting/qid/cancel 检查。

**当前 pending 仍为进程内存、无 TTL。支持页面刷新与网络重连，不支持服务重启或跨进程恢复。** 无人回答就保持等待，直到回答、取消或服务退出。此项没有增加持久化任务系统。

## 数据迁移与上线

- 模型库 schema 5 → 6：新增模型兼容组和连接内部版本，旧模型组留空。
- 消息表增加可空 JSON 文本列 `response_origin`；不推断或批量改写历史来源。
- 迁移在新版存储初始化时幂等执行；不删除旧数据。
- 实施和验收不停止、不重启当前 Agent 服务。运行中的 Python 模块不会因修改文件自动保证更新，需由开发者按现有部署方式安排重新加载。先处理需要保留的现存挂起任务；本次不提供跨重启保存。

## 验证

```powershell
python -m pytest -q tests
node --check server/static/js/app.js
node --test tests/test_retry_ui.cjs tests/test_auth_keys.cjs
```

专项：`test_reasoning_state.py`、`test_reasoning_replay.py`、`test_model_retry_pending.py`，覆盖临时 SQLite 迁移/公开字段隔离、同代理跨模型、消息重建、主/串行/并行子挂起恢复、停止、准备失败、取消、qid 并发及计费边界。Node 测试直接执行真实前端函数的 DOM/HTTP 桩，验证卡片重新开放与重复提交。

浏览器验收使用独立离线进程（固定回环端口，临时资源，真实引擎+模拟模型，禁止出站网络和工具）：

```powershell
# 终端一；5 分钟自动到期，端口占用直接失败，不停止任何已有服务
python tests/retry_smoke_server.py --seconds 300
# 终端二；仅对上述临时页面进行标准 Playwright 操作，不注入页面 JS
python tests/retry_browser_checks.py
```

截图保存于 `tests/artifacts/retry-pending.png` 和 `retry-group-settings.png`。浏览器脚本不随 pytest 默认收集，需已有 Playwright/Chromium。未进行真实付费供应商请求，因此不能声称验证了所有上游的行为或实际跨模型密文兼容性。
