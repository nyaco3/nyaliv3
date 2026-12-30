# server —— nyaliv3 Agent HTTP 服务

基于 Flask 的 Agent 后端。已保存会话由后台 `RunManager` 驱动模型与工具循环，HTTP 接口提交操作、订阅事件并投递回答。对外使用自定义请求体和 NDJSON 事件，不是 OpenAI 接口。

第一次跟踪请求见[开发上手](../docs/development.md)。推理状态兼容与模型重试分别见 [reasoning_state.py](../reasoning_state.py) 和 [model_retry.py](model_retry.py)。

## 蓝图结构（前后端分离）

| 蓝图 | 文件 | 路由 | 职责 |
| ---- | ---- | ---- | ---- |
| `web`（前端） | `server/web.py` | `/`、`/static/*` | Agent 控制台：对话控制台（`templates/`、`static/`） |
| `api`（后端） | `server/api.py` | `/api/roles`、`/api/models`、`/api/conversations`、`/api/chat`、`/api/answer` 等 | 角色、模型、会话、运行控制与流式对话 |
| `auth`（认证） | `server/auth/http.py` | `/api/auth/*` | 登录、会话与凭据管理；应用级钩子检查请求来源与访问权限 |

`ConversationStore`（[conversations.py](conversations.py)）默认使用 `server/conversations.db`（SQLite WAL）。引擎在执行过程中及收尾时提交非 system 消息历史，`save_messages` 在 `BEGIN IMMEDIATE` 事务中比对，只重写首个差异及之后的行。HTTP 订阅结束不等于后台执行或写库结束。

> 旧版单文件 JSON（`server/conversations.json`）可通过
> `python -m server.migrate_json_to_db` 一次性导入 SQLite。

`create_app()` 注册页面与业务 API 蓝图，再通过 `install_auth` 安装认证蓝图和请求检查。直接调用工厂不执行 `python -m server` 的[用户资产迁移](../docs/user-assets.md)。

## 部署 ZIP

在项目根目录执行：

```bash
python build_deploy.py --dry-run --verbose  # 预览清单，不生成 ZIP
python build_deploy.py                     # 输出 dist/nyaliv3-deploy.zip
```

支持 `-o 路径.zip` 指定输出、`-x GLOB` 追加排除规则。包内文件以项目根目录为基准，
可直接解压到部署目录。包含后端、前端静态资源、角色及工具资源；不包含本机
`config.py`、数据库及其旁文件、用户记忆、`.nyaliv3/`、`user-assets/`、`.user-assets-state/`、虚拟环境、测试和旧 ZIP。

首次部署安装依赖并按下节启动，无需准备 `config.py`。模型连接和 API Key 在网页的
模型源设置中配置。升级已有部署时保留数据库、用户资产和迁移状态，备份要求见[用户资产与迁移](../docs/user-assets.md)。Linux 使用 `run.sh` 前需先创建 `.venv` 并在其中安装依赖。

## 启动

在项目根目录安装依赖并启动本地模式：

```bash
python -m pip install -r requirements.txt
python -m server  # 默认仅监听 127.0.0.1:5002，本地免认证
```

浏览器访问 `http://127.0.0.1:5002`。不要通过反向代理或端口转发暴露本地模式。

### 生产部署：HTTPS 反向代理

让后端监听回环地址，由反向代理提供 HTTPS。将示例域名换成浏览器实际访问的域名：

```bash
python -m server --mode authenticated --host 127.0.0.1 --port 5002 \
  --origin https://agent.example.com
```

Nginx 在 HTTPS 站点中转发到后端，并保留公开请求的 `Host`：

```nginx
location / {
    proxy_pass http://127.0.0.1:5002;
    proxy_set_header Host $http_host;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

`host_forbidden` 表示后端收到的 `Host` 不在 `--origin` 对应的允许列表中。
检查实际运行的启动参数，以及代理是否把 `Host` 改成了后端地址。若公开入口使用非默认端口（如 `8443`），
`--origin` 也必须带该端口（如 `https://agent.example.com:8443`），而不是后端监听端口 `5002`。
生效后可访问 `https://agent.example.com/api/auth/status` 确认不再返回 `host_forbidden`。
认证边界和首次引导见[认证核心说明](auth/README.md)，服务端公钥管理见 [auth_keys.py](auth_keys.py)。

也可作为模块集成到其他 Flask 应用：

```python
from server import create_app
app = create_app()
```

## 接口

两种模式都校验 Host。浏览器写请求需携带同源 `Origin`、CSRF Cookie 及 `X-CSRF-Token`（取自 `GET /api/auth/status` 的 `csrf_token`）。非浏览器客户端显式发送 `X-Nyaliv3-Client: native`，不能混用 Cookie、Origin 或 `Sec-Fetch-*`。认证模式下业务接口还需有效登录会话（浏览器 Cookie 或原生 Bearer）。

### `GET /api/roles`

列出新会话可选角色（下面节选一个角色和部分工具）：

```json
{
  "roles": {
    "nyaliv3_code": {
      "display_name": "Nyaliv3 Code",
      "name": "Nyaliv3 Code",
      "description": "代码助手：理解、分析、修改、重构、优化代码",
      "needs_cwd": true,
      "tools": ["read_file", "write_file"],
      "tool_display_names": {"read_file": "读取文件", "write_file": "写入文件"}
    }
  }
}
```

- `display_name` —— 前端展示名（取自 `ScenarioPrompt.display_name`，未设置时回退为注册名/类名）
- `name` —— 兼容旧字段，与 `display_name` 相同
- `needs_cwd` —— 是否由用户选择工作目录
- `tools` —— 工具注册名（函数名）列表；实际会话还受模型能力和会话工具策略限制
- `tool_display_names` —— 工具注册名 → 前端展示名映射（`Tool.display_name`）

### `GET /api/cwd-options`

返回新建对话时可选的默认工作目录（浏览器端拿不到本机路径，由后端提供）：

```json
{
  "current": "Y:\\...\\nyaliv3",
  "desktop": "C:\\Users\\xxx\\Desktop",
  "desktop_exists": true,
  "recent": ["Y:\\MyFolder", "Y:\\AnotherProject"]
}
```

- `current` —— 服务进程当前工作目录 `os.getcwd()`
- `desktop` —— 用户桌面目录 `~/Desktop`（不存在时 `desktop_exists=false`，前端可禁用该选项）
- `recent` —— 最多 10 个最近使用的有效会话工作目录，按最近使用倒序；独立保存在
  `conversations.db`，删除历史会话后仍保留，已不存在的目录会被自动清理。

### `GET /api/directories`

为网页文件夹浏览器只读枚举主机目录。省略 `path` 时返回可访问的磁盘根入口；传入
绝对目录路径后返回其父目录和直接子目录（不返回文件，也不执行创建、修改或删除）：

```json
{
  "path": "Y:\\MainFolder",
  "parent": "Y:\\",
  "directories": [{"name": "Projects", "path": "Y:\\MainFolder\\Projects"}],
  "roots": [{"name": "Y:", "path": "Y:\\"}]
}
```

该接口同样受应用级来源与认证检查保护。

### 模型源 API

运行时配置来自 `server/model_sources.db`，由 [model_sources.py](../model_sources.py) 管理。当前 schema v9 使用两级结构：`model_connections` 保存连接名、基础地址、协议、provider、API Key、网络设置和缓存键偏好，`models` 通过 `connection_id` 关联连接；删除连接行会级联删除模型。初始化时在事务内迁移支持的旧库，失败回滚。旧连接默认跟随环境。

- `endpoint` 推荐填写基础地址，如 `https://example.com/v1`。兼容旧的 `/responses` 或 `/chat/completions` 后缀，运行时按 `api_type` 拼接。
- 连接级 `cache_key_override` 默认关闭，即不采纳上游返回的缓存键。
- 模型级 `supports_vision` 控制图片输入。图片生成、File API、音频、视频开关仅适用于 Responses；视频还需开启 File API。

连接源的公开响应提供 `has_api_key` 和 `proxy_mode`，不返回 `api_key` 或 `proxy_url`。

#### 连接源网络设置

`POST /api/model-sources` 和 `PATCH /api/model-sources/<id>` 可带以下字段。`POST /api/model-sources/fetch-models` 也接受这两个字段，但仅用于本次拉取，不写库。

```json
{"proxy_mode":"custom", "proxy_url":"http://127.0.0.1:7890"}
```

- `system`（默认）：沿用 Requests 的环境代理行为。`direct`：忽略 HTTP、HTTPS 和 ALL 代理。保存这两种模式时不要传非空地址，已存地址会被清除。
- `custom`：HTTP 和 HTTPS 目标共用指定代理，不受 `NO_PROXY` 影响，连接失败不回退。仅在原本就是 `custom` 时可省略地址或传空串以沿用旧值。
- `proxy_url` 支持 `http://`、`https://`、`socks5://`（本地解析）和 `socks5h://`（代理解析）。SOCKS 必须带端口。可带 `用户名:密码@`，特殊字符须做 URL 编码；不接受非根路径、查询或片段。地址和 API Key 均明文保存在 SQLite 中，请保护数据库和备份。

同一连接下所有模型共享网络设置。对话、子代理、审批、标题、媒体请求和模型列表按实际连接选路，不改变进程环境、浏览器或通用 HTTP 工具。切换网络不改变连接唯一键、模型 ID 或推理兼容标记。

本机 `POST /api/model-sources/chatgpt` 的 `login` 操作支持相同字段，省略时沿用已注册账号的设置。授权成功后保存显式选择；若随后同步失败，可重试同步。换票、身份验证、刷新、同步和撤销使用账号网络设置，系统浏览器自行联网。

#### `GET /api/model-sources`

按连接源分组列出配置：

```json
{
  "sources": [{
    "id": 1,
    "name": "主连接",
    "provider": "custom",
    "endpoint": "https://example.com/v1",
    "api_type": "responses",
    "cache_key_override": false,
    "has_api_key": true,
    "proxy_mode": "system",
    "models": [{
      "id": "my-gpt",
      "api_model": "gpt-example",
      "display_name": "My GPT",
      "supports_vision": true,
      "supports_image_generation": true,
      "source_id": 1,
      "source_name": "主连接"
    }]
  }]
}
```

#### `POST /api/model-sources`

原子创建一个具名连接源及 1~50 个模型；`name` 必填。批内 ID 重复、库内模型 ID
重复或连接配置重复均不写入任何数据。成功返回 `201 {"source": group}`。

```json
{
  "name": "主连接",
  "provider": "custom",
  "endpoint": "https://example.com/v1",
  "api_type": "responses",
  "api_key": "sk-...",
  "models": [{
    "id": "my-gpt",
    "api_model": "gpt-example",
    "display_name": "My GPT",
    "context": 128000,
    "supports_vision": true,
    "supports_image_generation": true,
    "price": {"miss": 1.0, "out": 2.0}
  }]
}
```

#### `POST /api/model-sources/<id>/models`

请求体为 `{"models": [...]}`，向既有连接源原子添加 1~50 个模型。成功返回
`201 {"models": [public_model]}`；连接源不存在返回 404，任一模型 ID 重复返回 409，
且整批不写入。

#### `PATCH /api/model-sources/<id>`

普通连接可部分更新 `name` / `endpoint` / `api_type` / `api_key` / `cache_key_override` / `proxy_mode` / `proxy_url`；`provider` 不可改。ChatGPT 托管连接只允许修改网络设置和 `cache_key_override`。成功返回 `200 {"source": group}`。

```json
{"name": "主连接（备用）", "endpoint": "https://example.com/v1",
 "api_type": "responses", "api_key": "sk-新值", "clear_api_key": false}
```

- `api_key` 省略或传空串 = **保持已保存的 Key 不变**（Key 永不回显，前端也无法回填）；
  只有 `clear_api_key: true` 才会清空凭据。
- 改后的 `endpoint + api_type + api_key + provider` 与其他连接源重复 → 409。
- 协议从 `responses` 改为 `completion` 时，若源下仍有模型开启图片生成、File API、音频或视频输入，返回 400；协议切换会把模型的默认 `reasoning_profile` 同步为新协议默认值
  （内置 `deepseek` 档保持不动）。
- 连接源不存在 → 404。

#### `DELETE /api/model-sources/<id>`

默认采用 restrict 语义：连接源非空时返回 409。只有显式传入
`?cascade=true` 才会级联删除其中模型；成功返回 204。

#### 兼容模型 API

- `GET /api/models`：继续返回旧版扁平 `{"models": [...]}`，每个模型新增
  `source_id` / `source_name`；`api_key` 永不返回。
- `POST /api/models`：保留旧扁平创建契约，并精确复用
  `endpoint + api_type + api_key + provider` 相同的连接；缺少连接名称时按 endpoint host 推导。
- `PATCH /api/models/<id>`：部分更新单个模型，可改 `display_name` / `api_model` /
  `context` / `supports_vision` / `supports_image_generation` / `supports_file_api` / `supports_audio` / `supports_video` / `max_output_tokens` / `reasoning_compatibility_group` / `price`
  （`price` 传 `null` 清空定价；`max_output_tokens` 为 1~1000000 的整数，传 `null` 表示不显式下发，
  沿用上游/代理默认值；responses 协议下发 `max_output_tokens`，completion 协议下发 `max_tokens`。
  该上限包含思考 token，Claude max 档建议显式调高）。
  **本地 ID 只读**——历史会话按它引用模型，传入不同的 `id` 返回 400；模型不存在返回 404；
  在 `completion` 连接下开启图片生成返回 400。成功返回 `200 {"model": public_model}`。
  `reasoning_profile` 不随编辑改写。
- `DELETE /api/models/<id>`：仅删除模型，保留空连接源。

如需导入旧版内置模型，可在项目根目录运行：

```powershell
python server/migrate_builtin_models.py
```

脚本跳过已有模型 ID，不读取 `config.py`。导入的 DeepSeek / Zen 连接凭据为空，使用前请在模型源管理界面或通过 `PATCH /api/model-sources/<id>` 配置。

## 历史会话数据库

会话创建后不能更换角色 key。继续对话时使用该角色的当前配置，已退役角色的旧会话只读。

空标题先取第一条非空用户消息的前 28 个字符。新会话还可能在后台请求模型生成标题（发送首条用户消息的前 2000 个字符，可能计费）；`GET / PUT /api/settings/title` 查看或指定标题模型，未指定时使用会话模型。后台结果不会覆盖手动改名。

每个会话可绑定自己的**工作目录**（`cwd` 列）：该会话内 `shell_exec` /
`glob` 等工具的参数缺省时，默认在该目录下执行；
未设置（空串）时回退为进程当前目录 `os.getcwd()`。工作目录同时注入
system prompt 的「环境信息 · 工作目录」行，随挂起恢复（`/api/answer`）继续生效。

### `GET /api/conversations`

分页列出历史会话（按最近更新倒序，不含完整消息）：

- `page` —— 页码（可选，默认 1，从 1 开始）
- `page_size` —— 每页条数（可选，默认 50，最大 200）
- `group` —— `all`（默认）、`none`（未分组）或已有分组 ID

```json
{
  "conversations": [
    {"id": "...", "title": "调整设置页面", "role": "nyaliv3_code",
     "model": "deepseek-v4-flash", "effort": "high", "thinking": true,
     "created_at": 1754450000.0, "updated_at": 1754450123.0,
     "message_count": 4, "last_message": "已更新设置页面。"}
  ],
  "page": 1,
  "page_size": 50,
  "group": "all",
  "has_more": true
}
```

`has_more` 表示按当前排序是否还有下一页（前端滚动到底部时据此继续加载）。

### `POST /api/conversations`

新建会话。`role` 和 `model` 必填，分别取自 `GET /api/roles` 的键和 `GET /api/models` 的本地 `id`；示例中的模型需已配置。

```json
{"role": "nyaliv3_code", "model": "deepseek-v4-flash", "effort": "high", "thinking": true, "cwd": "Y:\\MyFolder"}
```

- `needs_cwd=true` 时，`cwd` 可省略或留空（回退到进程当前目录）；非空时必须是已存在的目录，否则 400。
- `needs_cwd=false` 时，创建会话固定使用服务账户的 `~/Desktop`，忽略传入的 `cwd`，不检查桌面是否存在。

返回 `{"conversation": {...}}`（含 `id`、`cwd`、`history_revision` 与空的 `messages`）。

### `GET /api/conversations/<id>`

读取会话及公开消息历史。`history_revision` 与消息来自同一快照；不返回仅供模型回放的 `response_items`。
不存在返回 404。

### `GET /api/conversations/<id>/history`（Web 历史窗口）

同一数据库快照返回 `conversation`，含 `messages`、`history_revision`、`history_start`（零基绝对位置）、`history_total`、`history_mode`。位置不是 SQLite 主键，编辑、分支和重生成均使用绝对位置。

| 请求 | 客户端如何采用结果 |
| --- | --- |
| 无参数 | `page`：首次取最近 5 个用户回合，最多 120 条消息。超长单回合可跨页。 |
| `?before=S&revision=R` | 同版本，向前取不含 S 的一页；起点为 0 表示没有更早消息。版本不符返回 `409 history_conflict`，不能硬拼接。 |
| `?since_revision=R&start=S` | `delta`：从返回的 `history_start` 替换到末尾，不是单纯追加。空后缀也可能表示截断。日志过期、变更早于窗口或超过单次上限时返回 `reset`，用最近页替换。 |

服务端在消息写入事务内记录首个差异位置，每会话保留最近 64 个变更版本。旧库自动建表，不回填旧历史。`detail_deferred: true` 表示工具原文或子代理事件已折成摘要；展开时取 `GET /api/conversations/<id>/history/<绝对位置>?revision=R`，返回 `{message}`（无内部推理状态）；版本不符返回 409。

Web 分支使用 `POST /api/conversations/<id>/branch?window=1`，提交 `message_index`、`expected_history_revision`，只返回新分支的最近页；旧调用不受影响。恢复活跃回合用 `/run?replay=1&window=1`，`recovery.history_offset` 是消息前缀窗口的绝对起点，事件游标不变。

### `PATCH /api/conversations/<id>`

可更新 `title` / `model` / `effort` / `thinking` / `cwd` / `group_id` / `temperature` / `top_p` / `service_tier`，不能更换角色。`needs_cwd=false` 时忽略 `cwd` 修改。

### `DELETE /api/conversations/<id>`

删除会话；不存在返回 404。**该会话正在后台执行时返回 409**（先取消再删除）。

### 上下文折叠（`/api/conversations/<id>/compact`）

长会话里最占上下文的是较早的**工具输出**、**工具调用的大参数**（`write_file` 正文等）与
**思考**。折叠把「折叠线」之前这几类内容**只在发给模型的视图里**折叠；user 消息与 assistant
的可见正文、工具名永远不动：

| 内容 | 折叠方式 |
|---|---|
| tool 消息正文（> 300 字符） | 清空，只留成败：`[已折叠·成功]` / `[已折叠·失败]` / `[已折叠]`。成败看结果的 `ok`；命令类结果还要 `exit_code == 0`（`ok` 只表示「命令执行了」，pytest 失败时 `ok` 仍为 true，`exit_code` 非 0 判失败）。工具名在 `tool_calls` 里本来就保留，故不重复；截取开头片段对 JSON 结果没有信息量，故不留。≤ 300 字符的结果（如短报错）原样保留 |
| `tool_calls` 参数 | **按值折叠**：递归把 > 200 字符的字符串值缩成「开头 100 字符 + `…[已折叠，原 N 字符]`」，`path` 等小参数保留，整体仍是合法 JSON，重复折叠幂等；半截 / 非法 JSON 原样不动 |
| `reasoning_content` / `reasoning_summary` / `response_items` | 仅在**最近一条 user 消息之前**的轮里移除（`content` 与 `tool_calls` 保留，Responses 路径走「content + tool_calls 重建」分支） |

**折叠不改变数据库里的消息原文和前端回放**——`_persist_conversation` 提交完整非 system 历史，所以折叠不能
原地改 seq。折叠线存会话 KV（namespace `compaction`，key `state`），不改表；
`MessageSeq.to_list()` 是完整原文（落库口径），`MessageSeq.to_model_list()` 是折叠视图
（`client.py` 两条请求路径使用）。

- **轮** = 一条 assistant 消息 + 紧随其后的全部 tool 响应（一次模型请求与它的工具调用）；
  user 消息不属于任何轮。折叠线 `k` = 第一个保持原样的轮号（0 起），轮 `[0, k)` 被折叠，
  `k ∈ [0, 总轮数-1]`（最后一轮永远受保护）。切点总落在 assistant 边界，tool_calls 与响应的配对
  不会被拆开。轮号不存储，由 `prune_upto`（折叠线在非 system 消息序列里的下标，与
  `messages.seq` 同一坐标系）与历史推导。
- **当前回合内的思考不折叠**：同一次用户回合的工具循环里，DeepSeek 一类接口要求回传
  `reasoning_content`，缺了会 400。因此最近一条 user 消息之后的轮，即使在折叠线之前，也只折叠
  工具输出与大参数、保留思考与推理密文；`response_items` 内 `function_call` 的 `arguments`
  会同步改写，与 `tool_calls` 保持一致。
- **失效校验**：检查点保存被折叠前缀的指纹（role / tool_call_id / tool_calls 的 id+名称 /
  正文，user 消息剥离尾部本地时间注记）。历史被编辑或截断导致对不上时，本次按原文发送，
  不改库；用户重新设定即覆盖。其后追加消息不影响有效性。
- **旧检查点兼容**：v1（按回合）检查点的 `prune_upto` 语义不变，直接可用，下次写入升级为 v2。
- **缓存**：折叠改写旧前缀，Prompt Cache 在折叠线之后失效一次；下一条 user 消息到来时，原当前
  回合里已折叠的轮会开始移除思考，前缀会再变一次。因此只在用户 / 模型显式触发时折叠。
- 折叠线之前的图片内联缩略版（长边≤768）；音频只保留附件描述。未折叠区不再按缓存冷热、数量或请求体积降档，旧 `image_replay` 状态不再读取。撤销折叠时从原件重新构造。fork 继承主对话折叠视图。
- 折叠后旧工具输出无法回看，只能重新执行对应工具；模型工具的 System 说明要求先把结论写进正文。

#### `GET /api/conversations/<id>/compact`

返回折叠线与滑条大纲：

```json
{
  "compaction": {
    "active": true, "fold_before_round": 5, "prune_upto": 21, "total_rounds": 9,
    "folded_tool_outputs": 4, "folded_arguments": 2, "dropped_reasoning": 5,
    "chars_before": 12500, "chars_after": 6100,
    "created_at": 1759000000.0, "updated_at": 1759000000.0,
    "stale": false
  },
  "outline": {
    "total_rounds": 9,
    "rounds": [{"round": 0, "msg_index": 1, "preview": "帮我看看这个bug…",
                "tools": ["write_file"], "tool_calls": 1,
                "foldable_chars": 2100, "reasoning_chars": 200, "current_turn": false}]
  }
}
```

`preview` 是该轮所属提问（最近的前一条 user 消息）的预览；`current_turn` 表示该轮属于最近一条
user 消息之后的回合（思考保留）。`stale=true` 表示库里有折叠线但与当前历史不一致，已按「未折叠」
报告。`chars_*` / `foldable_chars` 是字符数，**不提供 token 估算**：字符到 token 的比例随语言、
代码、JSON 差异很大，粗估会严重失真（实测对一个约 385K 的上下文估出 400K+）。前端用
`outline.rounds[0..k)` 的 `tool_calls` 求和显示「含 N 次工具调用」，拖动滑条无需再请求。

#### `POST /api/conversations/<id>/compact`

设定折叠线（**设定语义**：可前进也可后退）。请求体 `{"fold_before_round": int}`，`0` 等价于撤销。
成功返回与 `GET` 相同的 `compaction` 对象（不含 `outline`）。越界 / 类型错误 400（旧字段
`fold_before_turn` 不再接受）；会话不存在 404；**会话正在运行或等待输入时 409（需先停止）**。

#### `DELETE /api/conversations/<id>/compact`

撤销折叠（等价于 `fold_before_round = 0`），409 规则同上。

#### 前端入口

「模型与上下文」卡里「上下文」标题旁的小按钮（生效时带小圆点），点击在按钮旁弹出小窗
（`position: fixed`，不被右栏裁切；Esc / 点击外部关闭）：折叠线滑条（按轮）、折叠范围
（含多少次工具调用）、应用 / 撤销。会话运行中整体置灰并提示先停止。

#### 模型工具 `fold_context`（需用户批准）

角色开关 `enable_context_fold = True` 时，`prepare_prompt` 注入工具与一段 System 使用说明
（开关默认 `False`；当前 [预置角色](../prompt/roles.json) 中由 `test`、`nyaliv3_code`、`backend_designer` 开启，实例设置可覆盖）。工具参数：`question`（必填，向用户说明为何折叠，
展示在批准卡片上）与 `keep_rounds`（1–200，默认 6，最后一轮算 1）。它是 `confirm_interactive`
工具：引擎产出 `confirm` 段并挂起，卡片显示「保留最近 N 轮不折叠」；用户（或全局权限策略：完全放行 /
审批模型）点「允许」后由 `resume_execute` 折叠，**下一轮请求即生效**；拒绝则历史不变，并向模型返回
`denied`。`execute()` 永不直接折叠。引擎恢复路径为此向 `resume_execute` 注入
`__message_seq__` / `__state_store__` / `__conversation_id__`，`resume_agent` 在应用回答前先挂载折叠线。
护栏：

- **单调前进**：只会把折叠线往后推，不会撤销用户在滑条上设定的折叠线；且只有新增范围里确实有
  内容可省时才移动（否则视图不变，移动只会白白让缓存失效）；
- **最后一轮永远受保护**；当前回合内的思考不会被移除；
- **仅主对话**：工具标记 `main_scope_only`，`make_subagent_prompt` 会移除它及其 System 说明
  （fork 子代理保留 schema，调用时直接拒绝）；`resume_execute` 内再校验 seq 上是否挂载了主对话折叠线；
- **幂等**：没有更多可折叠内容时不改任何状态。

## 后台运行时（Runtime v1）

已保存会话的 Agent 执行由进程内 `RunManager`（`server/runtime/manager.py`）
在后台线程承担，HTTP 请求只负责**提交命令**与**订阅事件**：

```text
POST /api/chat ──提交──▶ RunManager worker ──▶ run_agent()
                          │ append(event, seq++)
                          ▼
                    会话事件缓冲（内存环形）
                          │ fan-out
   订阅 ◀── GET /api/conversations/<id>/events?since=N
```

- **浏览器断开 / 刷新不再中断执行**；重新打开会话按事件游标续看。
- 事件 `seq` 在同一会话内跨回合单调递增，客户端据此去重与补播。
- 同一会话至多一个活跃 Run；冲突立即返回 409，不排队阻塞。
- 计划任务（cron）与 HTTP 回合共用同一执行入口，其过程同样进入事件流。
- **「停止」必须显式调用取消接口**，断开连接只是不再接收。

**已知边界**：事件缓冲和待答检查点在进程内，重启会中断活跃 Run，已落库历史仍可查看。收到 `reset` 时先用 `GET /api/conversations/<id>/run?replay=1` 重新取状态；有 `run.recovery` 时按其 `messages`、`events` 重建并从 `cursor` 续订。若已无活跃回合，重新读取会话历史。

### `GET /api/conversations/<id>/run`

后台 Run 状态快照。`status` 取值：`idle` / `queued` / `running` /
`waiting_input` / `done` / `failed` / `cancelled`。

```json
{
  "status": "waiting_input",
  "run": {"run_id": "…", "kind": "chat", "pending": {"type": "question", "id": "…", "question": "…", "options": ["A", "B"]}},
  "last_seq": 128,
  "base_seq": 1
}
```

`run.pending` 是**完整的挂起事件**，前端刷新后据此原样重建问题 / 确认卡片。

### `GET /api/conversations/<id>/events?since=N`

订阅会话事件流（NDJSON）。先补播 `seq > N` 的缓冲事件，再实时推送；
进入 `waiting_input` 时**不结束**，用户回答后的恢复段继续推给同一订阅。

除引擎事件外，额外包含控制段：`run_start`、`run_wait`、`run_end`、
`reset`（游标越界，重新获取快照）、`ping`（保活）。

### `POST /api/conversations/<id>/cancel`

协作取消当前 Run，成功受理返回 202。执行中的 worker 在取消检查点停止，关闭上游流并保存已产生的内容；没有可取消的 Run 时返回 409。断开订阅不会触发取消。

### `POST /api/chat`

#### 已保存会话：提交操作，不提交历史

```json
{
  "conversation_id": "…",
  "operation": "append",
  "expected_history_revision": 12,
  "client_turn_id": "客户端为本次操作生成的唯一 ID",
  "model": "deepseek-v4-flash",
  "content": "继续上次的讨论",
  "follow": true
}
```

- `append`：提交 `content`，追加一条用户消息。`edit`：另外指定用户消息的 `message_index`，以新内容替换该消息并重新生成，不保留之后的消息。
- `regenerate`：仅指定回复起点的 `message_index`（assistant 或 subagent）。保留该位置之前的消息，从该位置重新生成；不传 `content`、附件、Skill 或时区。
- `message_index` 是会话历史的绝对零基位置。`append` 与 `edit` 可传 `attachment_ids`、`manual_skill`、`timezone_offset`；没有正文时至少需要一个附件。
- `expected_history_revision` 取自创建或读取会话时的 `conversation.history_revision`，须与用于显示和定位消息的快照匹配。落库消息改变才增加版本；修改标题、用量和设置不会增加它。已保存会话拒绝请求体中的 `messages`，场景和工作目录由服务端读取。
- `client_turn_id` 必填，1～128 字符。同一会话当前根回合仍在内存时，用同一个 ID 重试会接回已有 Run；它不是跨回合或跨重启的永久幂等记录。
- `409 history_conflict` 表示请求的历史版本过期（响应附当前 `history_revision`），应刷新历史并保留草稿，不应自动重发。`409 run_busy` 表示该会话已有活跃 Run。

#### 共用选项与无会话调用

`model` 必填，取值见 `GET /api/models`。`effort` 默认 `high`，可选 `none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max` / `persistent`（兼容旧值 `fast`、`turbo`，旧 `ultra` 转为 `max`）；`thinking` 默认 `true`，`none` 强制关闭、`persistent` 强制开启。已保存会话也可传 `temperature`、`top_p`、`service_tier`、`reasoning_deadline`，随已接受回合更新会话设置。

**持续推理（`persistent`）**：ChatGPT 套餐（SIWC）使用实验性兼容映射 `reasoning.effort: "disabled"`，不发送 `experimental.persistent` 或托管 `clock`，保存的时限不生效。其他 Responses 请求使用 `reasoning.experimental.persistent.deadline`，不发送 `reasoning.effort`，在顶层 `tools` 添加由上游执行的 `clock`。`reasoning_deadline` 为时限字符串，去除首尾空白后最多 64 字符，空串或 `null` 恢复 `24h`。其他档位保留该设置但不下发。不检查上游支持的时长，不自动续期。DeepSeek 风格 Chat Completions 仍直传 `reasoning_effort`，通用 Chat Completions 不下发强度；均不追加系统提示词。

`follow: true` 令后台 Run 的同一条流跨挂起与恢复，并提供 `run_start` / `run_wait` / `run_end`。默认 `false`，流在挂起时结束，`POST /api/answer` 可另开一条流。

不关联会话的调用仍传 `role`、`model` 和非空 `messages`，不持久化历史。`messages` 采用 `MessageSeq.to_list()` 兼容格式；system 消息由 `role` 生成，不应传入。

#### 响应（application/x-ndjson 流式）

每行一个 JSON 对象。除模型增量外还包含引擎事件；后台 Run 会为缓冲事件分配 `seq`，`follow: true` 时还会发送运行控制段。常见事件如下：

| 段类型      | 字段 |
| ----------- | ---- |
| `reasoning` | `content` |
| `content`   | `content` |
| `tool`      | `id`、`index`、`name`、`content`、`new` |
| `image` | `image`：已落盘图片引用（`id`、`filename`、`mime_type`、`dimensions`、`url` 等，不含 Base64） |
| `tool_result` | `content`、`ok`：执行提示；有 `tool_call_id` 时用它归属调用，`raw_json` 可选 |
| `finish` | `content`：如 `stop`、`tool_calls`，表示一次模型请求结束；`tool_calls` 后还要执行工具 |
| `question` / `confirm` | `id`、`question`、`tool`；带 `auto` 的确认仅展示，不需回答 |
| `question_answered` | 后台恢复段的 `id` 和 `answer` |
| `error` | `content`：流内错误；即使 HTTP 状态为 200 也要处理 |

```text
{"type":"content","content":"已完成检查。"}
{"type":"finish","content":"stop"}
```

工具调用循环在**服务端**完成：当模型请求工具时，服务端会执行工具、
把结果写回消息历史并再次请求模型，客户端只需持续读取该流即可。

## 角色配置与注册

[roles.json](../prompt/roles.json) 包含两个内置角色 `nyaliv3_code`、`test`，以及可归档的预置角色 `scenario_designer`、`backend_designer`、`minecraft_player`。`GET /api/settings/roles` 返回可管理的角色和工具目录，和新建会话用的 `GET /api/roles` 不同。

通过角色管理修改提示词、工具和开关。`python -m server` 启动时使用 `user-assets/roles/<key>/` 保存实例定义或预置角色差异，不修改出厂文件；未配置 `asset_root` 的 `SettingsStore` 仍用 SQLite。导入导出见[用户资产与迁移](../docs/user-assets.md)。内置角色可重置；归档角色不再供新建选择，但已有会话仍可继续；[退役角色](registry.py)的旧会话只读。

自定义工具必须由服务端提供：配置只接受 `prompt/role_tools.py` 中的工具 ID。需要用 Python 扩展引擎时，仍可通过 `PromptRegistry.register()` 注册程序化角色：

```python
from prompt import ScenarioPrompt
from server import PromptRegistry, create_app
from tools import ReadFileTool

class MyProductionPrompt(ScenarioPrompt):
    tools = [ReadFileTool()]

reg = PromptRegistry()
reg.register('my_role', MyProductionPrompt, name='我的角色', description='生产环境角色')

app = create_app(registry=reg)
app.run(port=5002)
```

### 安全阀与连接断开

`create_app(max_rounds=None)`（默认）不限制工具调用轮数；
如需防止模型反复请求工具导致死循环，可设为有限值（如 `16`）。

**无会话且本地访问的独立请求**仍随 HTTP 连接执行：连接断开会关闭引擎和上游模型流。
**已保存会话及认证访问的请求**由后台 Run 执行，断开只取消订阅。已保存会话要停止生成，
须调用 `POST /api/conversations/<id>/cancel`；已产出的内容会在取消收尾时写回会话库。

### 交互式工具说明

CLI 专用的交互式工具（如 `simple_question`，其 `execute()` 会调用 `input()`
阻塞等待终端输入）在具体工具类上标记 `interactive = True`。
Web 服务（`server/engine.prepare_prompt`）不会直接过滤这类工具，而是通过
`tools.to_web_tool()` 把能翻译的（如 `CliSimpleQuestionTool`）替换为
Web 挂起版 `WebSimpleQuestionTool`（`web_interactive = True`）。

Web 挂起版工具不会同步执行 `execute()`，而是：

1. 产出 `{"type": "question", "id": ..., "question": ..., "tool": ...}` 流段
2. 将检查点存入 [pending.py](pending.py)，结束当前引擎执行段。后台 Run 进入 `waiting_input`，不占用执行线程；`follow` 或 `/events` 订阅保持打开。检查点无 TTL，但不会跨进程重启保留。
3. 前端展示问题输入框，用户回答后 `POST /api/answer` 恢复对话
4. 回答以 tool 消息写回历史，Agent 继续流式输出（支持链式多次提问）

`POST /api/answer` 请求体：`{"question_id": str, "answer": str, "stream"?: bool}`。
后台 Run 传 `"stream": false` 表示**只投递答案**（返回 202 JSON），从既有的 `follow` 或 `/events` 订阅接收后续事件；缺省时另开 NDJSON 流。本地无会话直连路径始终返回流。问题不存在或已消费时返回 409；若 `tool` 为 `__model_retry__`，`answer` 必须取当前 `retry_actions` 中的 `value`，无效动作返回 400。

`__model_retry__` 的 `code` 为 `oauth_reauth_required` 时，`reauth_profile` 是需重新授权的 ChatGPT 别名。本机页面可通过已有登录接口授权；仅在原问题仍有效时提交 `retry`，不重新发送用户消息。

**确认类工具**（同时设置 `web_interactive = True` 和 `confirm_interactive = True`，如 `shell_exec`、`delete_file`）不走 question 输入框，而是产出专用确认段：

1. 产出 `{"type": "confirm", "id": ..., "question": ..., "tool": ...}` 流段
2. 前端渲染「允许 / 拒绝」确认卡片（无自由输入框）；后端通过 `cmd` 展示待执行命令或目标路径（路径另带 `cmd_label`）；
   工具可通过 `confirm_payload(t_args)` 追加附加信息（如命中危险黑名单时
   带 `danger: True` 与 `danger_reason`，前端据此渲染红色危险提示横幅）
3. 用户点击后 `answer` 为 `"允许"` 或 `"拒绝"`，由工具覆写的
   `resume_execute(answer, ...)` 自行判断放行或拒绝
4. 权限策略已自动决策时，`confirm.auto` 携带结论，卡片只读，不挂起也不调用 `/api/answer`。

`GET / PUT /api/conversations/<id>/tools` 查看或更新当前会话禁用列表（请求体如 `{"disabled":["shell_exec"]}`，名称须来自可选工具）。禁用在执行及恢复时拦截，不改写已构造的 system 或工具 schema；子代理共享根会话策略。

其他无法翻译的交互式工具仍会被过滤，避免请求阻塞。

### 图片视觉工具

角色默认开启 `enable_read_image`，可单独关闭。Web/计划任务在构造 Prompt 时读取当前模型的
`supports_vision`：值为 `false` 时同时从 system 工具说明与 function schema 中移除该工具，
执行层仍会二次校验。工具把本地文件、data URL 或下载后的 HTTP(S) 图片统一保存到当前
会话的 `<cwd>/<数据目录>/pics/`（数据目录默认 `.nyaliv3`，可在「设置 → 个性化 → 运行数据目录名」改为任意以 `.` 开头的单层目录名，对应个性化字段 `data_dir`；图片、附件、截图、超长结果与 `~/<数据目录>/skills` 同步使用该名称，已有文件不自动迁移），按 SHA-256 内容哈希命名并在 tool 消息中持久化 Artifact
引用；SQLite 只保存路径、MIME、哈希和来源标签，不保存 Base64。构造视觉模型请求时再读取
Artifact：Responses 使用 `input_text` / `input_image`，Chat Completions 使用
`text` / `image_url`。因此图片可跨轮次、挂起恢复和服务重启继续使用，也可在不同视觉模型
之间切换；切换到不支持视觉的模型时保留 Artifact 引用但不发送图片。图片 token 随主对话
请求统一统计。网络下载限制 20 MB，并拒绝本机、内网和保留地址。

未折叠图片在无 File API 时沿用长边≤1568 的内联副本；支持 File API 时上传校验过的原图，以 `input_image.file_id` 和 `detail=high` 引用。供应商可能自行缩放。未折叠历史图片也会发给当前视觉模型的供应商；无 File API 时多图仍可能触发网关 413。

### 音视频与 Files API

沿用会话附件入口、授权 ID 和上传限制（单文件 20 MiB，单批 50 MiB）。新音视频在登记时冻结大小和内容哈希，发送时重新核对；旧普通附件不会追溯转换。音频支持 WAV、MP3、M4A、WebM、Ogg 容器，不直接解码裸 PCM。无 File API 时使用 `input_audio.audio_url`（单个 data URL ≤50 MiB）；有则用 `input_audio.file_id`。模型切换到不支持音频时不发送音频字节。

视频仅主代理可用 `read_video(attachment_id, prompt)`：执行时校验会话授权，独立非流式 Responses 请求仅声明 `video_read`，引用和工具一律 `execution=server`。主对话仅收到文字分析，不回放视频帧或音轨。无客户端模式，不依赖 FFmpeg；独立请求由供应商另行计费。视频时长、编码和解码限制由供应商检查。

上传使用同一连接的 `/files`（`purpose=user_data`）。进程内按连接、凭据、MIME 和内容哈希合并并发上传，最多缓存 512 个引用、30 分钟，重启后可重新上传。缓存过期、删除会话或关闭开关不会删除供应商已接收的文件；远端保留期由供应商决定。
### 图片生成

场景默认允许图片生成；角色可用 `enable_image_generation = False` 关闭。只有模型配置
`supports_image_generation=true` 且协议为 Responses 时，主模型才获得本地函数工具
`generate_image(path, prompt, overwrite=false)`。主模型不会直接看到供应商原生
`image_generation`；本地工具执行时才发起独立图片生成请求，并按 `path` 将结果写入当前 cwd
内的目标资源路径。

工具的 `function_call_output` 直接返回最终绝对路径，因此下一轮模型天然知道图片位置，无需
临时 system 消息或额外复制步骤。生成图片引用绑定到对应 tool 消息，SQLite 只保存路径、哈希
与生成元数据，不保存 Base64；前端通过受会话引用约束的
`GET /api/conversations/<id>/generated-images/<image_id>` 显示图片。

### 子代理：类型、模型选择与挂起恢复

工具签名：`subagent(task*, type*, model?, effort?, parallel?, system?, cwd?)`（`*` 为必填；schema 与描述
刻意保持静态，工具列表位于缓存前缀最前端）。核心实现见 `server/subagent.py`。

#### 三种类型（`type`）

| type | 上下文 | 工具集 | 模型 / 推理强度 |
|------|--------|--------|-----------------|
| `read` | 独立（system + 任务 user 消息） | 只有 `read_only=True` 的工具 | 按「子代理模型列表」选择 |
| `work` | 独立 | 子代理可用的完整工具集（历史默认行为） | 按「子代理模型列表」选择 |
| `fork` | 深拷贝主代理历史，尾部追加 user 分叉指令后续写 | 与主代理相同的 schema | 固定沿用主模型（忽略 `model`），默认继承强度，可显式覆盖 `effort` |

- **只读白名单**：`Tool.read_only` 默认 `False`，新工具默认不进 read。当前白名单：
  read_file / list_dir / glob / grep / file_info / convert_to_markdown / read_image /
  load_skill / shell_get_output / 记忆类 read·list·search / minecraft_get_block / todo。
- **硬边界**：`subagent`（及其他 `streaming=True` 工具）、`main_scope_only` 工具
  （fold_context / schedule）、CLI `interactive=True` 阻塞工具——read / work 直接从工具集
  与 system 描述中移除；fork 为了缓存保留 schema，调用时由 `_ForkPrompt` 返回拒绝桩，
  写回一条失败的工具结果（不产生任何副作用）。
- **按子模型分配能力**：非视觉子模型不给 `read_image`。角色允许生图时，支持生图的 work
  子模型可使用 `generate_image`，不要求主模型支持生图。read 始终不能生图，fork 沿用主模型工具集。
- **参数校验**：缺 `type` / `task`、`type` 非法、`model` 不在列表中时**不启动子代理**，
  直接写回 `子代理未启动：<原因>` 的失败结果，主模型可修正后重试。

#### fork：前缀缓存继承

fork 的首次请求 = 主代理上一次请求的完整输入 + 本轮 assistant + 同轮已执行的工具结果 +
分叉点。fork 继承 system 原文、tools、主模型、默认推理强度、Prompt Cache
路由键、上下文折叠线（`compaction`）和附件快照。图片回放档位由折叠线直接决定，无需单独持久化。

```
主代理 seq                                   fork seq
system / 历史 / assistant(tool_calls)    ══  逐字节相同
tool(同轮已执行的调用)                    ══  逐字节相同
                      ── 分叉点 ──           tool(本次 subagent 调用 → 中性占位 FORK_STARTED_RESULT)
                                             tool(同轮其后的调用 → 未执行占位 FORK_SKIPPED_CALL)
                                             user(分叉指令：身份切换 + 任务 + 规则)   ← fork_base 之后才是分支自己的内容
```

**分叉指令走 user 通道**（尾部追加一条 user 消息），tool 位置只留占位。曾经把指令写进
发起分叉的那次 `subagent` 调用的 tool 结果里（本意是让 fork 留在同一工具回合、不改写前缀），
实测模型两次都把它当成“子代理的返回值”，并据此推断“fork 没跑起来”：tool 结果是最低权限
通道，继承来的历史里这个位置本来就是主代理收返回值的位置，加强措辞无效。

- **缓存代价（已知并接受）**：新的 user 消息会结束当前工具回合，多数上游此时会剥离本回合
  更早的思考块，缓存边界因此退到「当前回合起点」；分叉点之前的历史回合照常命中。回合越长，
  fork 首个请求未命中的部分越多，且是一次性的（fork 后续轮次命中自己的前缀）。度量方法：
  对比 fork 首个请求 usage 里的 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`。
- **分叉指令不是用户消息**：首行固定为 `FORK_DIRECTIVE_MARK`（`【系统注入 · 子代理分叉指令 · 非用户发言】`），
  `engine._latest_user_message`（权限审批取「用户最近一条消息」）与 `_freeze_round_time`
  （本轮时间注记）都会据此跳过它，否则系统注入的任务会被当成用户意图。
- **权限边界不变**：指令里明确写了「需要用户确认的操作照常发起确认」；fork 的工具调用
  仍走与主代理相同的权限审批链路。
- 同轮排在分叉调用之后、尚未执行的调用在 fork 分支里写入「未执行」占位，保证每个
  tool_call 都有响应。结论只从分叉指令之后提取（`fork_base`），避免把继承来的主代理回复
  或指令本身误当结论。

#### 子代理模型列表（设置页 → 子代理）

`GET / PUT /api/settings/subagent`。`python -m server` 使用 `user-assets/config/subagents.json`；未配置 `asset_root` 的 `SettingsStore` 使用 `app_settings`（namespace `subagent`，key `models`）：

```json
{"models": [{"model": "deepseek-v4-flash", "note": "当仅为简单的探索任务，使用此模型", "effort": "low"}]}
```

- `note` 必填（主模型选择的依据），最长 500 字，内部空白折叠为单行；最多 12 个模型，不可重复；
- 设置中的 `effort` 可选原生强度档位，`null` 表示继承主代理（包括 `persistent`）。工具调用显式传入的 `effort`（`low` / `medium` / `high` / `xhigh` / `max`）优先于模型预设和继承值；fork 不使用子模型预设，显式改强度可能降低缓存命中率；
- `prepare_prompt` 每次请求对设置做一次快照：渲染进主代理 system 的「# 子代理模型」块
  （仅 `enable_subagent=True` 的角色），并作为调用时 `model` 校验的依据；模型源已删除的条目
  自动不展示。`model` 留空 = 沿用主模型，system 中注明这只是最后回退。

#### 会话状态隔离（独立 todo）

子代理与主代理共用 `conversation_id`。子代理作用域下，工具拿到的会话状态存储是
`SubagentStateStore` 视图（namespace 追加 `@sub:<id>`）：子代理的 todo 是一份独立清单，
不会覆盖主代理待办。其快照以 `subagent` 包装段下发（前端渲染在子代理卡片内），落库时每个
namespace 只保留最终快照；子代理结束后清理隔离副本。

#### 挂起恢复与结论

Web 路径为 work / fork 保留 `web_interactive=True` 工具；read 以 `allow_pending=False` 构造，
显式禁止挂起（它会进入并行组，见下节「同轮工具调用的并行执行」）。子代理调用
它们时，`question` / `confirm` 作为顶层 NDJSON 段下发，主循环与子循环上下文（含
`agent_type` / `fork_base` / 子模型强度）一起存入 `PendingQuestionStore`；`POST /api/answer`
按 `agent_type` 重建子 Prompt（fork 重新挂载主会话折叠线）后恢复子循环，子任务完成后将结论写回
主代理的 `subagent` 工具调用，再继续主循环。该流程支持连续挂起。

子代理**轮数上限与主循环一致**（`SUB_MAX_ROUNDS = None`，跟随调用方传入的
`max_rounds`），不再使用独立的低上限。结论取「最后一条不带 `tool_calls` 的
assistant 正文」；子循环被中止（轮数超限、未知 finish 原因、上游报错）或没有
结论轮时，写回主代理的是显式的「未完成 + 中止原因 + 最后进展」，`subagent`
完成段与落库的 `role='subagent'` JSON 同时带上 `aborted` / `error` / `agent_type`
字段，中止原因也以 `error` 事件写入过程供回放。

### 同轮工具调用的并行执行

模型一次返回多个 `tool_calls` 时，引擎（`engine._execute_calls`）按调用顺序切段：

```
calls = [grep, read_file, subagent(read), edit_file, glob, subagent(read)]
         └──────── 并行组 1 ───────────┘  └ 屏障 ┘  └──── 并行组 2 ────┘
```

- **可并发调用**：声明 `parallel_safe=True` 的工具，以及允许并行的子代理。相邻的
  可并发调用（≥2 个）组成并行组同时执行；单个可并发调用照常串行。
- **子代理调用级覆盖**：可选布尔参数 `parallel` 优先于 `type`：`true` 允许本次
  read / work / fork 进入并行组，`false` 强制串行；**未提供**时保持旧规则：read 可并行，
  work / fork 串行。不设置 schema 默认值，省略与显式 `false` 含义不同；非布尔值
  （包括 `null`、数字和字符串）直接写回失败结果，不启动子代理。
  模型仅应对无依赖、无写入冲突的任务设置 `true`；不会自动检测文件或外部资源冲突。
  并行 fork 继承**进入本组时**的父历史（包括之前屏障的结果），不含同组兄弟结果；
  需要前一个结果时应使用串行屏障。该参数不改变子工具集和授权要求，read 仍禁止挂起；
  work / fork 的确认照常挂起并按调用顺序排队展示，兄弟已完成的任务不会在恢复时重跑。
  CLI 接受并校验该参数，但仍同步执行，不额外启动线程或给旧 runner 传入新参数。
- **屏障**：其余调用一律按原顺序串行——写类工具、todo、挂起 / 交互式工具、显式
  `parallel=false` 的子代理以及未设置该参数的 work / fork。屏障前的并行组全部完成后，
  才执行屏障及后续调用。
- **白名单**：`Tool.parallel_safe` 默认 `False`，与 `read_only` 相互独立（`read_only` 管能否
  给只读子代理，`parallel_safe` 管能否与别的调用同时跑）。当前：read_file / list_dir /
  file_info / glob / grep / convert_to_markdown / read_image / load_skill / shell_get_output /
  记忆类 read·list·search / minecraft_get_block。`todo` 虽是只读但会读改写会话状态，不并发。
- **开关**：环境变量 `NYALIV3_PARALLEL_TOOLS` = 组内最大并发数（默认 8，上限 32）；
  `0` / `1` 关闭并行、全部串行。

实现要点（`engine._run_parallel_group`）：

1. **线程**：每个调用一个独立 `threading.Thread`，在 `contextvars.copy_context()` 副本里
   驱动**原有**生成器（`_execute_one_tool` / `_execute_subagent_stream` 不变）。Flask app
   上下文、模型仓库、设置仓库都是 ContextVar，子线程默认不继承。不复用 RunManager 线程池
   （嵌套等待会饿死有界池）。
2. **暂存 seq**：每个调用写自己的 `MessageSeq`，全部结束后按**调用顺序** `adopt` 进主 seq——
   历史与 Prompt Cache 前缀与串行逐字节一致；`read_image` 经 seq 暂存的图片也不会挂错调用。
3. **事件**：父生成器从队列实时转发，仍是唯一向外 yield 的地方。普通工具结果按完成先后到达
   （前端按 `tool_call_id` 归属）；子代理事件按 `id` 交错（前端按子代理卡片路由）。子代理
   按调用顺序依次启动（前一个的 start 段到达后才启动下一个），实时卡片顺序 = 回放顺序。
4. **取消 / 关闭**：子调用拿到组级级联取消信号（`_ScopedCancel`：Run 取消或本组停止任一成立）；
   子代理经模型流心跳秒级退出。旧直连路径浏览器断开时的 `gen.close()` 不会置位 Run 取消信号，
   组级信号负责停下子代理，中止原因写「连接关闭」而非「用户取消」。无论哪种退出，父线程都
   **等待全部已启动线程结束**（会话锁只由 Run 线程持有，绝不留孤儿线程），每个已启动调用都有
   tool 结果；排队中尚未启动的调用与串行路径一样保持未响应，由 `repair_unanswered_tool_calls`
   收尾。
5. **异常**：子调用内部异常（工具自身异常照旧写回失败结果，不算此类）会停止本组、为缺结果的
   调用补失败结果，再原样上抛，语义与串行时内部异常一致。

recovery 快照（`runtime/manager.py::_RootSnapshot`）按**来源**压缩：新事件只与同来源
（主回合 / 各子代理）的最后一条合并。并行子代理的增量段交错到达时若只看全局上一条将
几乎无法合并，长时间运行会顶到条数上限并截掉最早事件。

相关离线测试：[引擎与工具事件](../tests/test_engine_logging.py)、[运行时与挂起恢复](../tests/test_runtime_logging.py)、[子代理模型设置](../tests/test_subagent_models.py)。
