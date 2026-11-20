# Grep 工具：安装 ripgrep

`GrepTool` 使用系统中的 [`ripgrep`](https://github.com/BurntSushi/ripgrep)（命令名 `rg`）作为搜索后端，不提供 Python 回退实现。

## Windows

任选一种方式：

```powershell
winget install BurntSushi.ripgrep.MSVC
# 或
scoop install ripgrep
# 或
choco install ripgrep
```

## macOS

```bash
brew install ripgrep
```

## Linux

```bash
# Ubuntu / Debian
sudo apt install ripgrep

# Fedora
sudo dnf install ripgrep

# Arch Linux
sudo pacman -S ripgrep
```

## 验证

```bash
rg --version
```

命令应输出 ripgrep 版本。安装后需重启 Nyaliv3 服务或终端，使新的 `PATH` 生效。

## 搜索行为

- 递归搜索目录，并遵循 `.gitignore`、`.ignore` 和全局 git ignore。
- 默认跳过隐藏文件和二进制文件，行为与 ripgrep 一致。
- `pattern` 使用 ripgrep 正则语法。
- `encoding` 继续传给 ripgrep（支持其编码标签）；错误返回失败文本和退出码，部分结果伴随的 stderr 保留为警告。

## 结果格式与上下文

无需新增工具或格式参数。`context_lines=N` 表示每个命中行前后各取 N 行；重叠或相邻窗口合并，原文缩进、空格和空白行均保留。模型看到的是按文件组织的残缺源码：

```text
/project/service.py
8 def run():
9     needle = True
10 
...
25     return needle
/project/other.py
3 needle = 1
```

路径每个文件只出现一次；每行采用 `行号 原文`，不连续区间用 `...` 分隔。正常模型结果不附带 `ok: true`、`count`、`truncated: false` 等包装；无命中显示 `无匹配。`。真实截断、单行截断、警告和错误仍明确保留。

内部结构仍有 `ok`、`matches`、`count` 和截断标记，供前端/raw JSON 使用：`matches` 改为每文件一项 `{path, content}`；`count` 是已接纳的命中数，不再等于文件项数。模型格式器同时识别历史逐命中结构（`行号:命中` / `行号-上下文`），仅在展示时合并；不迁移或改写历史数据。

## 预算与安全边界

| 参数 | 默认 | 有效范围 |
| --- | ---: | ---: |
| `max_results` | 50 | 1–1000 个命中 |
| `context_lines` | 0 | 0–100 行 |
| `max_line_chars` | 300 | 50–16000 字符 |
| `max_total_chars` | 8000 | 200–60000 字符 |

- 数值转换失败（含 NaN / 无穷大）回到默认值，合法数值钳制到范围内。
- **先按文件/行号去重，再计量**。总预算覆盖最终源码展示中的路径、行号、原文、换行、`...` 和单行截断标记；诊断信息不占源码预算。
- 单行超过上限时保留前缀并附 `…[截断]`；总预算不足时优先缩短当前命中的前文窗口，保住命中行。连命中行也容纳不下则停止，不返回超预算源码。因此预算可能还有少量未用空间；任何省掉所请求上下文的情况都会明确标记结果截断。
- 达到 `max_results` 后仍检查是否存在额外命中；只有真实额外命中、预算不足或安全上限触发才报告截断，不因“刚好达到条数”误报。最后一个已选命中的后文仍保留。
- ripgrep JSON 流最多扫描 20000 个事件，单事件最多 1 Mi 字符，搜索限时 30 秒；达到安全边界会中止本次 rg 子进程并附截断/警告，不影响 Agent 服务。超大单行事件可能在解码前被拒绝，需要缩小搜索范围或直接读取目标文件。

模型纯文本转换只解开已知工具的状态包装；嵌套结构采用可读字段/列表，不递归删除用户数据中的 `ok`。文件正文、HTTP body、命令输出等字符串不重新解析，未知工具、无状态包装 JSON 和文本工具的原始 JSON 字符串均保持原样。
