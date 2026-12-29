# 在 nyaliv3 中使用 ChatGPT 套餐

适用于个人电脑上自用的 nyaliv3。登录通过系统浏览器完成，推理走 OpenAI 的公开 Responses API。工具、历史和子代理由 Nyaliv3 调度。无需读取 Codex CLI 凭据。模型和可用额度取决于账号、工作区与实际授权。

## 首次使用

在项目目录中激活自己的 Python 虚拟环境。推荐 Python 3.12。新安装可运行以下命令。

```sh
python -m pip install -r requirements.txt
python -m server --mode local
```

从旧版升级，请重新执行 `python -m pip install -r requirements.txt` 并重启服务，以安装身份验证和 SOCKS 代理所需的依赖。

1. 在运行 Nyaliv3 的电脑上打开 http://127.0.0.1:5002 或启动时指定的本机地址。
2. 打开「设置 → 模型源管理 → 使用 ChatGPT 套餐」。为当前工作区取一个别名，例如 personal。只使用小写字母、数字、下划线和横线，以字母开头，最多 32 位。
3. 选择「登录网络模式」（默认沿用账号设置，首次跟随环境），点击「Continue with ChatGPT」。在系统浏览器检查应用名、工作区和权限。5 分钟内完成登录，回到 Nyaliv3 查看结果。
4. 在模型选择器中选择同步的模型，例如「GPT 6.3 Astra」。建议先发送一句简短文字，再试一个只读工具。若只授权了身份，勾选「重新申请套餐权限」并再次登录。
5. 目录变化时点「同步模型」。同步后的 GPT 显示名不再带「ChatGPT · 别名」前缀，版本和后缀仍保留；非 GPT 模型保留上游名称。已有目录在下次同步时更新显示名，模型 ID、API 模型名和模型源名称不变。其他账号或工作区使用不同别名。已绑定的别名只能重新授权原有注册。退出前选对别名，点击「退出授权」。删除模型源仅移除目录，退出后目录可留给历史会话。

登录网络模式控制服务端的换票、身份验证和后续请求，系统浏览器仍按自己的网络设置打开授权网页。授权成功后保存所选模式。之后可在该连接的「网络设置」中修改，无需重新登录。若授权成功但目录拉取失败，检查网络后点「同步模型」。代理地址格式和保存规则见[配置模型源](docs/workbench.md#配置模型源)。

## 套餐与额度

打开「设置 → 模型源管理」查看各 ChatGPT 连接的套餐和最近一次用量快照。服务端只有在已验签的身份信息或官方响应中实际收到相关数据时才展示。用量百分比针对对应时间窗口，不能换算成剩余请求次数或总积分余额。窗口快照和积分余额仅在本进程短暂保留，15 分钟后、令牌轮换或窗口重置后可能不再显示。未返回时请使用[官方用量页面](https://chatgpt.com/settings/usage)。

公开的 SIWC 接口未保证返回这些数据。 Nyaliv3 可选地读取 Responses 请求附带的 Codex 用量响应头和 `codex.rate_limits` 事件，不发额外探测请求，不读取其他客户端的凭据，也不根据模型名或本地 token 消耗推算余额。

## 续期和恢复

- 续期返回新 ID Token 时，先原子保存待验证的凭据，再按接收时间验证签名、签发者、受众、有效期和原账号。公钥获取中断后，下一次请求或「同步模型」会继续验证。收到新 ID Token 后，验证完成前不发起模型调用。若未返回新 ID Token，保留原有身份绑定并保存轮换结果。
- 刷新时，明确未建立连接的故障可由模型请求自动重试。若响应超时、响应损坏或进程退出，且新凭据尚未保存，无法确定旧刷新令牌是否已经使用，服务会停止续期，避免重复提交。
- 提示「刷新结果未知」时，在本机暂停卡片点「重新登录并继续」，用原账号和工作区授权。成功后继续当前模型轮，不重放已执行的工具。也可在设置中重新登录，再回到卡片点「已登录，继续重试」。仅重试或重启服务不能解锁续期。
- 若签名、账号等校验失败或刷新端点明确返回失效错误，清除该连接的令牌并保留注册信息。待验证时退出会优先撤销最新的刷新令牌。
- 普通 HTTP 401 保留会话，请核对工作区与授权范围。若服务明确报告访问令牌过期，下一次请求在允许续期时刷新。403 按具体的权限、资格或策略问题处理。套餐限额错误可能来自应用上限，不能据此断定整个套餐余额为零。
- [官方错误恢复说明](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery) · [凭据保存要求](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) · [Codex 用量格式参考](https://github.com/openai/codex/blob/main/codex-rs/codex-api/src/rate_limits.rs)

## 命令行

图形界面和以下命令使用同一份凭据。请用启动服务的系统用户在同一项目内执行，操作后刷新页面。

```sh
python -m chatgpt_oauth login personal
python -m chatgpt_oauth status personal
python -m chatgpt_oauth sync personal
python -m chatgpt_oauth login personal --consent
python -m chatgpt_oauth logout personal
```

## 授权与数据

- 用量包括选用该模型的聊天、子代理、标题和审批等请求。额度不足时不会自动改用 API Key。独立配置为其他提供方的模型仍按原有方式计费。[管理用量](https://chatgpt.com/settings/usage)
- 登录只监听临时的 127.0.0.1 端口。每次登录使用独立的 state、nonce 和 PKCE。身份通过 OIDC 验签后才保存。轮换使用文件锁和原子替换。刷新结果不确定时需要重新登录，以免复用已轮换的令牌。
- 凭据在当前系统用户的 ~/.config/nyaliv3/chatgpt/ 下，以本地 JSON 保存，未另行加密。Unix 目录权限为 0700，凭据文件为 0600。请保护好主目录，勿把凭据提交、同步或发送给他人。以同一用户执行且有任意文件访问权限的工具仍可能读取这些文件。仅在可信个人环境使用，勿将服务端口暴露给他人。不要在共享部署中复用个人模型库或授权。远端撤销未确认时，请到 ChatGPT 设置断开应用。
- 本地登录管理界面仅在 local 模式提供。此功能不提供多用户隔离。切换模型继续已有会话会将必要历史发送到所选模型。
- 套餐路径禁用 Files 上传、音视频和托管图片生成。原 API Key 连接仍按自己的配置工作。目录未声明上下文长度时使用 128000 作为本地估计，未声明图像输入时关闭视觉。
- [官方登录文档](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) · [预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)

## 本地验证

运行 `python -m unittest discover -s tests -v`。设置环境变量 `NYA_TEST_LOOPBACK=1` 还会实际绑定临时回环端口。测试使用本地生成的身份令牌和模拟模型响应，不消耗账号额度。真实服务的可用性需要本人授权后确认。
