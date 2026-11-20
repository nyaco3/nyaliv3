# 本批改动说明：endpoint 规范化 / 采样参数 / 耗时统计 / 审批模型

## 接口与数据契约变化

| 项 | 变化 |
| --- | --- |
| `model_connections.endpoint` | 只保存**基础地址**（去掉 `/chat/completions`、`/responses` 与末尾 `/`）。每次启动 `ModelSourceStore._initialize` 幂等规整旧数据；若去后缀后与另一连接冲突则跳过该条（运行时拼接对两种写法结果一致）。 |
| 请求地址 | `client.endpoint_for` / `responses_endpoint_for` / `generate_image` 用 `model_sources.build_endpoint(base, api_type)` 拼接。写入时带后缀会被自动剥离。 |
| `POST /api/model-sources/fetch-models` | 新增。`{endpoint, api_key}` 或 `{source_id}`，服务端请求 `{base}/models`，返回 `{models:[{id, context?}], existing:[...], url}`。同源写保护，Key 不回显。 |
| `conversations.temperature / top_p` | 新增可空列（NULL = 默认，不下发）。`POST/PATCH /api/conversations`、`POST /api/chat` 均可携带；范围 0~2 / 0~1；`null` 或空串 = 恢复默认。仅主对话生效，子代理不使用。 |
| `messages.timing` | 新增可空 JSON 列：`{round,total_ms,ttft_ms,tps,completion_tokens,attempts}`。只在持久化视图（`to_list(include_tool_results=True)`）出现，**永不发给模型**（`fold_view` 同样剔除）。 |
| NDJSON `timing` 段 | 每个主对话模型轮在 `usage` 之后、`finish` 之前产出一次。 |
| 权限审批 | 审批模型支持 Chat Completions 与 Responses（`text.format` JSON Schema）。审批返回 `deny` 时不再直接拒绝：`confirm` 段带 `review:{model,decision,reason}`，转人工决定。`PUT /api/settings/permission` 不再限制协议。 |

## 耗时口径

- 总时长：发出请求 → 流结束（含尾部 usage 块）。
- 首字延迟：发出请求 → 第一个 reasoning / summary / content / tool 事件。
- TPS：`completion_tokens ÷ (总时长 − 首字延迟)`；`completion_tokens` 含思考 tokens；生成耗时 < 50ms 时按总时长计算。
- 重试时仅统计最后一次成功请求，`attempts` 记录总尝试次数。

## 前端

顶栏「温度 / top_p」滑杆（含「默认」）、每轮输出下方耗时小字、右下「总缓存命中率」、
计费 “+ ¥xxx” 飘字、左栏会话分组徽标、模型选择按供应商分组且运行中只读、
审批模型下拉按供应商分组（全部协议）、设置里「拉取 /models」按钮（填入卡片后再提交）、
状态栏滚动条主题统一（`static/css/extras.css`）。
