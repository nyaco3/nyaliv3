# 运行日志和只读工具的停止边界

## 运行与排查

`python -m server` 在构造持久化资源之前调用 `observability.configure()`，在正常退出时调用 `shutdown()`。单独创建 `create_app()` 不会开线程或文件；嵌入程序自行管理 configure/shutdown。CLI `chatgpt_oauth.py`、`python -m server.auth_keys` 分别使用 `oauth-cli/`、`auth-cli/` 子目录。按单进程单目录部署；多个服务实例请指定不同目录，不能让多个进程轮转同名文件。

| 环境变量 | 默认值 | 含义 |
|---|---|---|
| `NYALIV3_LOG_DIR` | `.nyaliv3/logs` | 相对服务启动目录解析，不跟随会话工作目录。使用私有本地磁盘，避免网络盘或公开 Web 目录。 |
| `NYALIV3_LOG_LEVEL` | `INFO` | DEBUG / INFO / WARNING / ERROR / CRITICAL；无效值回退 INFO。 |
| `NYALIV3_TOOL_TIMEOUT` | `30` | 每次隔离调用的秒数，支持小数，取值 `(0,3600]`。无效值回退 30。 |

`app.jsonl` 为全量，`model.jsonl` 为 `model.*` 事件及相应网络操作，`error.jsonl` 汇总 ERROR 以上。首次命中才创建。UTF-8、UTC、每行一个 JSON；分别 10/20/10 MiB，各保留 5 份历史，`.1` 最近。不同文件内容重叠，统计不要拼接三份。示例（PowerShell）：

```powershell
Get-Content .nyaliv3/logs/model.jsonl -Tail 200 -Encoding UTF8 | ConvertFrom-Json |
  Where-Object event -Match 'failed|interrupted|retry' |
  Format-Table timestamp,event,root_run_id,attempt,error_code,http_status,elapsed_ms
```

先按 `instance_id` / `root_run_id` 定位跨挂起任务，再按 `run_id` 区分各执行段；按 `invocation_id` 关联一次上游请求与用量账本。重试和凭据切换会换 invocation；并行请求的相邻行不一定相关。`network.response` 在流式请求中仅表示响应头已到，完整结果看 `model.request.*`；`model.retry.recovered` 与 `model.retry.exhausted` 区分恢复和耗尽。HTTP 状态不代表引擎成功，`run.finished` 也可为 `engine_error`，不改前端协议。快速成功 GET/HEAD 默认仅 DEBUG。

## 敏感信息与故障

只接收 `emit('领域.事件', level='INFO', **fields)`，不挂接 root/第三方 logger。事件名和分类字段只能传开发者定义的固定枚举；禁止把异常原文放入 reason 等字段。`exc=` 仅提取类型和最多 8 帧模块、函数、行号。结构字段列表在 `observability/events.py`。请求/Run/计费 UUID 可检索；模型、会话、子代理、任务、挂起、工具调用等标识以进程内带密钥摘要关联，重启后不能直接关联。不要把这些日志当作可公开分发的数据。第三方控制台、原有消息历史、用量账本与安全审计表不是该日志的输出，脱敏策略不替代对应业务策略。

业务线程只构造有界记录。独立写入线程使用 4096 条队列，为 ERROR 预留空间，满载时仍可能丢记录，查看 `diagnostics.dropped`。写入故障时输出安全控制台提示 `diagnostics.sink_unavailable` 并等待 30 秒再尝试相应文件；正常退出最多等待 2 秒。日志不是事务性账本。新增线程显式 `snapshot()` 并在工作函数中 `with bind(**fields)`；不要把绑定延伸到生成器向调用者 yield 的区间。

## 工具卡死

- 只在引擎执行内建 `list_dir`、`glob`、`read_file`、`file_info` 时，按实际类型启动一次性 Python worker。不是权限沙箱，不允许同名插件、子类或模型参数扩展白名单。不传递 MessageSeq、授权回调或存储对象。
- 父进程用临时文件传 JSON，不在命令行上展开内容。回复上限 32 MiB。等待时约每 50 ms 检查取消；停止仅终止本次子进程并沿用 RunCancelled，超时回写 `ok=false,error_code=timeout`。内核不可中断 I/O 下强杀也未必立即生效，等待 1 秒后由后台回收。超时不保证覆盖系统进程创建、临时文件 I/O、父进程结果落盘及数据库操作。
- `list_dir` 是单层枚举。递归 glob 的 `**` 不下钻符号链接或 Windows 目录重解析点；最多扫描 20,000 个条目（重复扫描和未命中也计入），递归状态深度不超过 256。达到预算即使零匹配也会返回 `truncated` 与 `count_is_lower_bound`。
- 内联工具、Shell、grep、浏览器、审批恢复与结果落盘不使用这条强杀路径。慢工具约 10 秒后记录 `tool.slow`，持续等待取消时记录 `tool.cancel_wait`；`phase=spill` 指父进程正在写超大结果。`tool.search.timeout` 表示 ripgrep 自身超时且可保留部分结果。停止不表示外部副作用已撤销。

## 验证

```powershell
$env:PYTHONIOENCODING='utf-8'
conda run --no-capture-output -n nyaliv3 python -m pytest -q tests -rs
conda run --no-capture-output -n nyaliv3 python -m pytest -q
```

`tests/test_observability.py` 覆盖真实轮转文件、脱敏、过载、流式断开、模拟 502 后恢复与真实子进程取消后同会话复用；`tests/test_isolated_tools.py` 包含卡死回收与平台专属目录链接案例。不要对正在运行的服务做强杀测试。
