# nyaliv3

**自己搭建的 Agent 工作台，按你的习惯做事，也有你喜欢的样子。**

在浏览器里和 Agent 一起读代码、查资料、跑任务。你选择模型和工作目录，在对话旁边查看工具调用、调整可用工具、跟踪后台进度。工作台运行在你自己的电脑或受信任的服务器上。

[本地启动](#本地启动) · [第一次对话](#第一次对话) · [用户手册](docs/workbench.md) · [部署与备份](docs/operations.md) · [开发指南](docs/development.md)

![nyaliv3 工作台：左侧是历史会话，中央是项目阅读示例，右侧只启用了列出目录工具](docs/images/workbench.png)

*真实界面，示例数据。图中 Agent 只根据用户提供的文件名给出阅读建议，没有读取文件。*

## 为什么叫 nyaliv3？

名字来自 **nya + alive**。`nya` 是一声「喵」，`alive` 取「生」的意思。末尾的 `3` 是字母 `e` 的镜像，也呼应了开发者的昵称 `nyaco3`。**v3 不是版本号！**

nyaliv3 最初是 nyaco3 给自己写的 AI 助手。写代码、做实验、参加比赛，每换一个任务，要用的模型、工具和提示词也跟着变。有些东西却一直想留下来：一套顺手的代码审查习惯，喜欢的阅读版式，还有界面上那些亲手画的星星、云朵和按钮。

后来，nyaliv3 里的 Agent 也参与了自己的改造。它和开发者一起设计角色卡、重做设置页面，还为自己写了启动迁移程序。升级前在数据库副本上演练时，它发现旧对话还在引用一个不符合新规则的角色 ID。最后，迁移程序为这个 ID 保留了例外，旧对话也就能继续使用原来的角色。

## 模型可以换，工作方式留给你

> 配置是偏好，角色是作品，会话是历史。

比如，接手一个陌生项目时，你可以先让 Agent 列出目录，再决定要不要让它读文件、运行测试或直接改代码。下次换个模型，仍然可以沿用这套工作方式。

- **给这次任务选工具。** 右栏的工具开关只影响当前会话及其子代理。遇到需要批准的操作，在对话里检查参数，选择允许或拒绝。
- **把工作方式保存成角色。** 将代码审查标准、输出格式和工具选择保存为 `.nyrole` 角色卡。别人可以预览后导入，不必复制你的会话或审批策略。
- **把长任务拆开。** 让只读子代理分别梳理入口和测试，在工作台查看进度、上下文用量和工具结果。网络中断后，可重新连接同一服务进程中的任务。

> **先了解权限边界。** 工作目录不是沙箱，写入和编辑文件并不一定弹出确认。模型请求可能包含历史消息、文件内容和工具结果。请用低权限账号运行，从不含敏感信息的测试目录开始。[工具与审批说明](docs/workbench.md#工作目录与权限)

## 本地启动

准备 Python 3.12（推荐）和一个可用的模型来源。已有实例请先看[升级与备份](docs/operations.md)，新版首次启动可能迁移数据。

### 安装向导（推荐）

下载并解压源码后，按系统启动向导。向导本身只需 Python 3.10+；如果没有合适的 Python，但已安装 `uv`，启动脚本会先询问是否用它安装 Python 3.12。

| 系统 | 打开安装向导 | 安装完成后启动工作台 |
| --- | --- | --- |
| Windows | 双击 `install.bat` | 双击 `start-local.bat` |
| macOS / Linux | `bash install.sh` | `bash start-local.sh` |

1. **选环境。** 不确定时选 `venv`，已安装 `uv` 也可以选它。两者都在项目目录创建或复用 `.venv`。也可新建或复用 Conda 环境、使用原生 Python 或指定解释器。直接安装到已有环境可能影响其他项目。
2. **选组件。** 用 ↑↓ 移动、空格勾选、Enter 确认、Esc 返回、Q 退出。不支持方向键的终端可用数字选择。浏览器工具和 ripgrep 默认勾选，源码版还可选择开发与测试依赖。
3. **核对计划并安装。** 安装依赖通常需要联网，使用系统包管理器安装 ripgrep 前会单独询问。向导会验证依赖并生成本机启动脚本，不会自动启动服务。要补装组件或更换环境，可重跑向导。

启动后打开 **<http://127.0.0.1:5002>**，继续[第一次对话](#第一次对话)。本地模式免登录，**不要通过代理或端口转发分享出去**。

### 手动安装

在包含 `requirements.txt` 的项目根目录执行对应平台的命令：

**Windows · PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m server --mode local --port 5002
```

**macOS / Linux**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m server --mode local --port 5002
```

浏览器打开 **<http://127.0.0.1:5002>**。以上命令只监听本机，免登录。若改用 Windows 的 `run.bat`，请先激活虚拟环境，默认端口为 `5001`。

**不要把本地模式通过代理或端口转发分享出去。** 在手机或其他电脑上使用，请按[部署指南](docs/operations.md)配置认证和 HTTPS。

### 可选工具：浏览器与文本搜索

只用浏览器打开工作台不需要额外安装。要让 Agent 操作网页或搜索文件内容，请在**运行服务的机器上**按需安装以下依赖。

**浏览器工具（`browser_*`）** 需要 Playwright 和 Chromium。用启动服务的账号，在项目根目录执行：

**Windows · PowerShell**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-browser.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

**macOS / Linux**

```sh
.venv/bin/python -m pip install -r requirements-browser.txt
.venv/bin/python -m playwright install chromium
```

**文本搜索工具（`grep`）** 需要 ripgrep，按系统选择一条安装命令：

| 系统 | 安装命令 |
| --- | --- |
| Windows（WinGet） | `winget install --id BurntSushi.ripgrep.MSVC -e` |
| macOS（Homebrew） | `brew install ripgrep` |
| Debian / Ubuntu | `sudo apt install ripgrep` |

在启动服务的终端运行 `rg --version`，应能看到版本号。如果安装时更新了 `PATH`，请重新打开终端并从新终端启动服务。

## 第一次对话

1. **连接模型。** 打开左下角「设置 → 模型源管理」。按提供商文档选 `Responses` 或 `Chat Completions`，填写 Endpoint 和所需的 API Key，添加并保存模型卡片。也可在符合授权条件的个人电脑上使用 [ChatGPT 套餐登录](ChatGPT-OAuth.md)。[逐项填写示例](docs/workbench.md#配置模型源)
2. **先试一句话。** 新建对话，选择模型和 `Nyaliv3 Code`，打开一个只放了 `hello.txt` 的测试目录。在右栏「工具」里只保留「列出目录」。发送「不要调用工具，只回复连接成功。」这一步用于确认模型能正常回复。
3. **再试一次工具。** 使用支持工具调用的模型，发送下面这条消息：

   > 只用 list_dir 列出当前工作目录第一层的文件名。不要读取文件内容，也不要修改任何文件。

   展开工具调用，核对请求路径和结果中是否有 `hello.txt`。如果只有文字回复，先检查模型是否支持工具调用，以及当前角色和会话是否启用了 `list_dir`。看不到调用记录时，检查「个性化 → 对话展示」的详情级别。

## 接下来做什么

| 我想…… | 从这里开始 |
| --- | --- |
| 设计角色、导入或分享角色卡 | [角色与角色卡](docs/workbench.md#角色与角色卡) · [文件格式](docs/user-assets.md) |
| 管理长会话、分支和附件 | [会话管理](docs/workbench.md#管理会话) · [文件与附件](docs/workbench.md#文件与附件) |
| 使用 Skill、子代理或浏览器 | [任务分工](docs/workbench.md#技能与子代理) · [浏览器与可视化](docs/workbench.md#浏览器与可视化) |
| 更换主题、字体和阅读布局 | [个性化](docs/workbench.md#个性化) |
| 换机、升级或恢复备份 | [部署与恢复](docs/operations.md) · [用户资产](docs/user-assets.md) |
| 调试工具调用或追踪流式响应 | [开发指南](docs/development.md) · [服务接口](server/readme.md) · [日志](docs/observability.md) |
| 排查连接或权限问题 | [常见问题](docs/workbench.md#常见问题) |

> 部署 ZIP 不包含 `docs/`、测试或本文配图。离线查阅完整手册请使用源码仓库。不要把部署 ZIP 当作用户数据备份。

## 许可

Copyright (c) 2026 nyaco3

本项目自有程序代码采用 **GNU Affero General Public License version 3 only**（`AGPL-3.0-only`），不含后续版本选项，不提供担保。完整条款见 [LICENSE](LICENSE)。修改本程序后通过网络提供交互服务，请按第 13 条显著提供免费获取该修改版对应源码的途径。

第三方组件及素材不因本声明改变许可，详见[第三方声明](THIRD_PARTY_NOTICES.md)。
