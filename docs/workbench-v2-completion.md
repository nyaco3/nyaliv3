# Workbench v2 交付与验证记录

## 范围

按 `workbench-v2-plan.md` 中已确认的 20 项需求实施。保留原视觉皮肤；底部用量条没有 hit/miss/out 图例。OHOS 比赛角色入口和专用 Prompt 已移除，旧会话保留历史、只读展示，不删除用户数据或全局 Skills。

### 已实现

- 模型入口移至发送按钮旁；Fast 合入思考强度弹层的闪电开关；累计命中率和 hit+miss+out 同行，去掉重复的总 tokens 文案；上下文条分色。
- 右栏合并为固定角色/会话信息与五个标签：工具、上下文、待办、计划、后台。工具可按会话禁用；待办直接展示。计划短标题与完整 prompt 分离，进入标签/手动刷新/动作响应时更新数据，倒计时只在本地运行，不轮询 schedule。
- 斜杠命令前缀筛选、IME 与异步竞态保护；Skill 可附带用户要求，快照跨回合保留；支持 /model、/effort、/fast、/fold。
- 模型请求中的 user 正文原样放入 `<text>`，不保证整段是合法 XML；内部需解析时才生成 CDATA 视图。元数据与 system 仍使用转义的 XML；时间不带时区后缀，原始正文及服务端元数据仍单独持久化。项目文件以 `<file path="...">全文</file>` 注入 system；分类统计兼容早期 project_file 快照但新消息不再使用该标签。
- 附件上传、粘贴图片、服务端文件浏览与选择；小文本内嵌，图片进入多模态请求，大文件引用路径。单文件 20 MiB、单次 10 个/合计 50 MiB、内嵌文本 32 KiB。历史引用不随意删除。
- 工具内部结构保留供执行器与卡片使用，模型侧统一精简为文本；保留原始文件/HTTP 数据和错误、退出码、任务 ID、续读位置等必要语义；read_file 明确提示截断。
- 子代理卡片显示模型和 effort；五档 effort 及折叠缓存影响说明；独立停止、切换模型接续完整消息序列，不重放已完成工具；跨模型过滤不兼容的推理回放，费用按实际模型归属。
- 分组弹层、自动模型标题及失败回退、运行会话扫光、原地编辑取消/二次确认、自托管 KaTeX 四种分隔符。

## 主要文件

- 前端：`server/templates/index.html`、`server/static/js/app.js`、`server/static/js/wb/{attachments,edit,files,math,rail,slash,subagent,usage}.js`、`server/static/css/workbench.css`、原有 CSS 与本地 `server/static/vendor/katex/`。
- 消息/持久化：`message.py`、`message_format.py`、`client.py`、`prompt/base_prompt.py`、`server/{db,conversations,api,app,registry}.py`、`prompt/__init__.py`。
- 服务模块：`server/{attachments,context_usage,title_generation,tool_policy}.py`、`tool_result_text.py`。
- 运行时：`server/engine.py`、`server/runtime/{manager,children}.py`、`server/{subagent,scheduler}.py`。
- 工具：`tools/{read_tools,shell_tools,schedule_tools,subagent_tool,context_tools,browser_tools}.py`。
- 测试：`tests/test_workbench_*.py`、`tests/test_workbench_ui.cjs`、`tests/workbench_smoke_server.py`、`tests/workbench_browser_checks.py`。
- 经删除确认移除：`prompt/ohos_compile_agent_prompt.py`。

## 追加的集成修复

1. 新增认证保护的 `GET /api/runs/active`，只返回活跃根运行的 `{runs:{cid:status}}`；前端可见且已认证时每 5 秒刷新列表运行标记，防重叠、防旧响应污染，覆盖已加载/搜索行，不重排列表，也不查询 schedule。
2. 补只读会话的 schedule 取消门禁（前后端）。
3. KaTeX CSS 只引用实际存在的 WOFF2 字体；更新资源清单哈希，保留许可。
4. 修复输入工具栏透明留白挡住发送/停止按钮的问题。
5. 浏览器工具允许根运行注入的 `__subagent_id__=None`，但明确拒绝真实子代理访问主会话页面；不放宽公开参数白名单。
6. 标题线程在断电中断时仍保留已持久化的截取标题；不自动重试收费请求。增加重开数据库与手动标题优先的回归测试，未引入新的恢复/重试策略。

## 最终验证

全部采用临时数据库、离线模型桩；未使用真实收费模型、未操作生产数据库、未执行 Git，也未重启或终止当前 Agent 服务。

- Python 语法：`python -m compileall -q server tools prompt message.py message_format.py client.py tool_result_text.py` 通过；最后的浏览器工具补丁另经 `py_compile` 验证。
- Python 全量：`python -m pytest -q tests` → **462 passed in 31.61s**（最终一次，含最后补丁）。
- JS：`node --check server/static/js/app.js` 通过。
- Node：`node --test tests/test_workbench_ui.cjs tests/test_retry_ui.cjs tests/test_auth_keys.cjs` → **51 passed，0 failed**。
- 真实 Chromium 隔离检查 → **13 项场景全部通过**，没有非预期 HTTP 4xx/5xx、没有浏览器错误。

浏览器场景：分组、OHOS 只读、五标签/工具开关/上下文、schedule 11 秒无轮询、四种公式分隔符、slash 前缀/需求保留、无图例用量卡、模型/Fast、文本/图片/服务端附件、后台自然结束后运行标记消失、子代理切换模型后父工具闭合、独立停止且父与兄弟继续、编辑取消不变/确认截断。

已直接查看隔离脚本产出的首页、上下文、子代理切换完成、编辑确认截图。截图在 `tests/artifacts/wb-*.png`。主会话专用 browser_open 当时因旧工具元数据白名单报错，修复由新增离线回归验证；页面验收来自独立 Playwright 脚本，不声称旧内存工具对象已被重新加载。

### 复现

在两个已授权终端分别运行：

```text
python tests/workbench_smoke_server.py --port 0 --seconds 900 --info-file tests/artifacts/wb-final-smoke.json
python tests/workbench_browser_checks.py --info-file tests/artifacts/wb-final-smoke.json
```

脚本核验服务标识与随机 nonce；固定离线子代理仅执行编排，其他工具和出站网络被拒绝。服务到期自行回收自己的临时资源，不提供关闭当前 Agent 的能力。旧版 PowerShell 不支持 `&&`，请逐条执行验证命令并检查退出码。

## 生效与边界

- 后端/工具完整生效需开发者按日常方式重新加载服务，随后强制刷新前端；本次没有代为重启。数据库兼容迁移在正常初始化时执行，不批量重写旧聊天。
- 子代理控制只适用于当前内存 runtime 的活跃子任务，在工具执行、待确认/待回答、终态或不安全边界返回 409，不强杀外部命令；不提供断电后的活跃子代理持久化恢复。
- 跨模型接续保留任务历史，但不保证跨模型 prompt cache 命中，也不回放不兼容 opaque reasoning。
- 自动标题、图片协议和模型切换的真实供应商请求没有在线验收；离线协议与集成回归已覆盖。未做移动端和全部历史 GenUI/visualize 的专项浏览器回归，不能将桌面 13 场景泛化为这些覆盖。
