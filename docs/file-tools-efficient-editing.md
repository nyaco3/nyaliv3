# 文件工具：紧凑输出、带版本行区间编辑

本批只改工具层，不新增工具，不更改模型推理回放、计费、数据库或审批。

## read_file

默认 `line_numbers=True`，输出为纯文本：

```text
/project/example.py
revision: sha256:<64 位十六进制摘要>

120 def load_config(path):
121     with open(path) as f:
122         return json.load(f)
```

- 行号从 1 开始，`start_line` / `end_line` 首尾均包含。
- `revision` 是**完整文件原始字节**的 SHA-256，包括 BOM、换行和未返回的部分；不是 mtime，也不是片段哈希。正常分页读取已扫描文件以计数，哈希在同一遍流式读取中完成，不缓存整个文件。
- 默认展示不把 BOM 作为首行正文，和编辑快照一致。原始 BOM 会在写回时保留。
- `line_numbers=False` 保留旧正文模式，不加路径、版本头或行号。原有截断/续读提示仍可能出现，不是保证整个返回值等于完整文件的下载接口。
- `max_chars` 仍按原文字符计量，不包含行号和版本头；默认 16000、上限 60000。
- `start_col` 从 0 开始，基于解码并按 universal-newline 规则处理后的原文字符，不含展示行号或 BOM（编号模式）。超长行截断有明确续读坐标；不能把片段当完整行直接覆盖。
- 读取失败返回明确失败文本，并通过工具状态回调标记失败；不会尝试把文件正文中的 JSON 当作工具状态解析。

## edit_file：旧文本模式保留

```json
{
  "path": "/project/example.py",
  "old_content": "DEFAULT_TIMEOUT = 30",
  "new_content": "DEFAULT_TIMEOUT = 60"
}
```

- 继续支持精确匹配、`use_regex=True`（MULTILINE + DOTALL、反向引用）以及 `multi_replace=True`。
- 优先最短且语义明确的唯一片段，不为局部修改重复整个函数。
- 默认多个匹配则拒绝；错误最多展示前 5 个匹配行号，不回显整段 `old_content`。
- 空 `old_content` 被拒绝，避免意外在每个字符之间插入。
- 本模式也可以额外传 `expected_revision`；不传时沿用当前文件的文本匹配定位。

## edit_file：批量行区间模式

```json
{
  "path": "/project/example.py",
  "expected_revision": "sha256:<照抄 read_file 返回的完整摘要>",
  "edits": [
    {
      "start_line": 120,
      "end_line": 122,
      "new_content": "def load_config(path):\n    with open(path, encoding='utf-8') as f:\n        return json.load(f)\n"
    },
    {
      "start_line": 180,
      "end_line": 180,
      "new_content": "DEFAULT_TIMEOUT = 60\n"
    }
  ]
}
```

- 最多 100 个区间，均针对**同一个修改前文件版本**，首尾包含。数组顺序不限，内部按原始位置处理，前一项增加行数不会改变后一项坐标。
- 所有参数、版本、越界和重叠先统一校验；任一项失败则整批不写入。
- 不允许把顶层 `old_content` / `new_content` 或开启的正则/多匹配选项与 `edits` 混用。顶层旧字段应省略，而不是传空字符串。
- `new_content=""` 删除区间。非空替换使用目标区间换行风格；若原区间以换行结束而新内容未带换行，自动保留这个边界，避免与下一行粘连。原本无换行的文件末行不强制加换行。
- 本版只支持非空闭区间，不提供 `end_line < start_line` 的隐式插入。插入可用一个已读取的邻接行作为替换锚点，在新内容中保留该行；创建空文件仍使用 `write_file`。
- 保存成功返回简短结果和新 `revision`，不重复全文。修改后行号发生变化，需要继续定位时重新读取。

## 文件一致性和权限

- 使用固定数量的路径条带锁协调本进程的 `edit_file`；写前再次检查文件身份、元数据与原始字节哈希。
- Windows 的句柄 `fstat` 与路径 `stat` 的 `ctime` 口径可能不同，因此不横向比较该字段；内容版本仍以 SHA-256 校验。
- 先写同目录临时文件并 flush/fsync，再替换目标。Windows 使用 `ReplaceFileW` 保留原文件 DACL 等元数据；不设置忽略权限合并错误的标志，也不在失败后降级到丢失 ACL 的普通替换。
- POSIX 复制原 owner/group、mode 及可读取的扩展属性（包含常见 ACL），复制失败则拒绝替换。该平台需在对应环境运行专项测试。
- 保留原 BOM、编码与未修改区域的换行。只读文件和多硬链接文件拒绝修改；后者避免原子替换静默拆开硬链接关系。
- 符号链接按真实目标路径处理，保留链接本身。
- 本机制**不是文件系统级跨进程 CAS**：任意外部编辑器不共享本进程锁，最终复核与替换之间仍有极小竞态窗口。不能据此宣称所有外部并发写入都可原子拒绝。
- `write_file` 等其他写入口的既有行为不在本批中重构。

## grep 与纯文本模型视图

参见 [grep-ripgrep.md](grep-ripgrep.md)。结果按文件显示一次路径，后接 `行号 原文`，不连续片段使用 `...`，命中上下文由已有 `context_lines` 控制。

工具内部状态、前端 raw JSON 和历史仍可保持结构化；`tool_result_text.py` 只在模型请求视图中解开已知工具包装，省去 `ok: true`、无意义的 false 标志和重复计数。错误、退出码、任务 ID、续读偏移、版本和文件引用保留。正文 JSON（文件内容、HTTP body、命令输出）不重新解释，未知工具与无状态包装的 JSON 不擅自改写。

历史 grep 逐命中结构仍可读取，但模型视图现在会合并窗口，历史前缀因此可能变化。旧数据不迁移、不删除。

## 验证

```text
python -m py_compile tools/file_snapshot.py tools/read_tools.py tools/write_tools.py tools/search_tools.py tool_result_text.py
python -m pytest -q tests/test_file_line_edit.py tests/test_file_snapshot_safety.py tests/test_file_tool_flow.py tests/test_search_text_efficiency.py tests/test_workbench_tools_text.py
python -m pytest -q tests
```

测试使用临时文件；真实 rg 冒烟在未安装 rg 时明确跳过；Windows DACL 与 POSIX mode 用例仅在对应平台执行。没有真实模型费用实验，不把字符减少量声称为实际 token 节省比例。

运行中的 Python 模块不会因源码修改自动保证更新。本批验证使用新测试进程，不停止或重启当前 Agent 服务，加载新工具由开发者安排。
