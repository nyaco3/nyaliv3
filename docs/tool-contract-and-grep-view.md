# 工具可选参数契约与 grep 前端视图修复

## 问题与根因

### 互斥参数在模型侧变成全部必填

`EditFileTool.to_dict()` 正确声明只有 `path` 必填，Python 执行接口也支持省略不属于当前模式的参数。
但 Responses 工具转换原来丢弃 `strict`，未显式关闭上游默认的严格 schema 归一化。
严格归一化可能把所有 properties 都设为 required，使批量模式必须提供旧模式参数；空字符串占位又会被执行端正确地判为混用。

修复在 `client._response_tools()`：

- 未声明时显式输出 `strict: false`，保持原有可选参数语义。
- 外部工具显式声明的 `strict: true/false` 原样保留。
- 不改注册表原 schema，不把所有参数改为可空，不对混用参数静默容错。
- 不放宽版本检查、行范围或权限检查；此变更不是删除工具自己的输入验证。

批量模式只发 `path`、`expected_revision`、`edits`（以及真正需要的公共参数）；
旧模式只发 `path`、`old_content`、`new_content` 及其可选参数。
不要发送空字符串或空数组作为“不使用另一模式”的占位。

## grep 为什么在前端仍是 JSON

工具执行/历史保存的是原始结构化结果；`tool_result_text.py` 只构建模型请求视图。
而工具详情原来展示 `raw_json`，因此模型已经看到源码，前端仍显示包装 JSON。
`read_file` 直接返回文本，前端自然也能显示新格式。

前端现在通过纯模块 `NyaWorkbench.toolOutput.sourceView()`：

- 仅将结构合法且成功的 grep 结果默认显示为源码片段。
- 兼容新按文件聚合结构、旧逐命中窗口，去重、合并相邻行，断区间显示 `...`。
- 保留空行、缩进、截断提示及额外警告信息。
- 按调用独立切换“原始 JSON / 源码”，原始字符串原样保留。
- 失败、非法结果和非 grep 保持回退；`read_file` 业务文本不做 JSON 解析。
- 所有内容用 `textContent`，不解释源码中的 HTML。
- 实时、历史回放、子代理和 hydrate 共用 `makeToolDetailAlert()`。
- 大小标签明确为原始结果字节数，不误称模型 token 或源码片段大小。

不修改 NDJSON 契约或数据库，不重写已有历史。静态资源版本更新，以便正常刷新取得新脚本。

## 验证

```text
python -m pytest -q tests
node --test tests/test_auth_keys.cjs tests/test_retry_ui.cjs tests/test_workbench_ui.cjs tests/test_tool_output_ui.cjs
python tests/tool_output_smoke_server.py --port 0 --seconds 600
```

`tests/test_tool_call_contract.py` 捕获真实请求 payload，经离线 Responses 流解析和真实引擎执行临时文件修改，
覆盖批量、旧文本、正则、多处替换、版本冲突及混用拒绝；同时将 Python 模型视图与 JS 展示进行逐字比较。
上游是离线桩，不能替代特定真实供应商的兼容验收。
`tests/test_tool_output_ui.cjs` 直接执行真实详情组件和实时/hydrate入口，验证切换与原文安全。

冒烟服务复用隔离 Workbench 环境，只监听随机回环端口；所有库位于临时目录，无付费请求和普通工具执行。
到期自然退出，只清理自己的资源，不操作当前 Agent 服务。

## 加载边界

Python 文件修改不会自动替换当前进程已加载的函数，当前模型请求的工具 schema 也不会因磁盘变化原地更新。
需要由开发者按部署方式加载新后端后，再在新请求上验证实际模型可省略参数。
仅刷新页面只能加载新版 JS，不能代替后端代码加载。
