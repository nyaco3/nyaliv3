# 认证运行、登记与恢复指南

> 实施目录：`D:\Program Files\nyaliv3`。本指南对应 2026-11-05 软件回归版本；2026-11-30 起登录页与“登录与安全”设置页已改版（仅前端，接口与认证逻辑未变），第 4、5、8 节已同步。
>
> 已实现并以隔离实例验证；**没有重启、停止或将正在运行的 Agent 服务切换为新模式**。Python 路由不会自动热更新，模板/静态文件却可能立即更新；旧后端与新前端混用可能无法初始化。请在本轮结束后自行安排窗口，同步部署前后端并重新启动，不要只刷新网页，也不要在 Agent 尚未完成当前工作时直接重启它。
>
> 产品决策见 [authentication-plan.md](authentication-plan.md)，接口见 [authentication-contract.md](authentication-contract.md)，底层边界见 `server/auth/README.md`。

## 1. 启动前确认实例目录

以下命令均从 D 盘工程根目录执行；配置默认路径相对于进程工作目录，而不是任意一个同名工程：

```powershell
cd "D:\Program Files\nyaliv3"
python -m pip install -r requirements.txt
```

公钥文件与运行状态库默认分别为：

```text
.nyaliv3/authorized_keys.json  # 唯一受信凭据名单，仅公钥及必要元数据
.nyaliv3/auth.sqlite3          # 挑战、候选、会话、撤销、审计；不是额外白名单
```

需要固定实例身份时，显式传入两个绝对路径。不要让不同实例意外共用它们。原有会话、模型源、设置的表结构不因认证改造迁移。

## 2. 本地自用：默认免登录

```powershell
python -m server
# 或
python -m server --mode local --port 5002
```

- 仅监听 `127.0.0.1`，通过 `http://127.0.0.1:5002/` 使用，不要求公钥文件存在或有效。
- 终端显著警告，页面显示“本地模式 · 未启用认证”。
- 不允许 `--mode local --host 0.0.0.0` 或其他非 `127.0.0.1` 绑定。
- 禁止将该模式通过 frp、反向代理、端口转发等暴露给其他设备。程序无法可靠识别穿透，警告不是自动防穿透保证。
- Host、Origin、CSRF 和跨站来源防护仍然生效；免登录不等于任意网站都可以调用本机 API。
- 任意能直接访问回环端口的本地程序都被视作所有者，不防御同权限恶意本地程序。

`run.bat`、`run.sh` 现在转发启动参数；无参数仍为 local。批处理参数错误返回非零时退出，避免无限重启刷屏。

## 3. 认证模式：回环也不能绕过

### 3.1 本机验证认证功能

```powershell
python -m server --mode authenticated --host 127.0.0.1 --port 5002
```

默认允许 `http://127.0.0.1:5002` 和 `http://localhost:5002`。A/B 在受支持的回环安全上下文使用；C 优先通过 `http://localhost:5002` 验证。IP 地址上的 Passkey 不在保证范围。

`localhost`、`127.0.0.1` 和正式域名的浏览器存储、Cookie 和 Passkey 适用范围并不相同。不要在一个地址创建 A/C 后假设可以直接在另一个地址使用。

### 3.2 云端 HTTPS 入口

推荐让 Flask 只监听回环，由代理提供 TLS：

```powershell
python -m server --mode authenticated --host 127.0.0.1 --port 5002 --origin https://agent.example.com --rp-id agent.example.com
```

如确有需要直接监听所有 IPv4 网卡：

```powershell
python -m server --mode authenticated --origin https://agent.example.com --rp-id agent.example.com
```

认证模式默认绑定 `0.0.0.0`，但 **不会自动把所有 Host 加入允许列表**。不指定 `--origin` 时，只接受列出的默认回环 Host；远程网页访问必须配置准确的 HTTPS Origin。

- `--origin` 可重复，每个值必须是无路径、查询和片段的准确 Origin。
- `--port` 优先于 `PORT` 环境变量，默认 5002。
- `--rp-id` 是 DNS 主机名，不包含协议或端口；默认从 HTTPS Origin 推导，只有回环时默认为 localhost。
- 不自动信任 `X-Forwarded-*`。代理应保留公开 Host，不能把任意客户端转发头当成认证依据。
- 远程 HTTP 不能替代 HTTPS。客户端签名不能防止会话令牌窃听或前端脚本被替换。

以 Nginx 为例，以下只是相关代理片段，不包含证书签发与完整站点配置：

```nginx
location / {
    proxy_pass http://127.0.0.1:5002;
    proxy_set_header Host $http_host;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

应限制直接后端端口访问，并在 TLS 入口配置请求体、连接数和速率限制。认证模式即便收到代理或 `127.0.0.1` 来源也不免认证。配置采用明确的公开 HTTPS Origin，因此代理后的 Web 会话 Cookie 仍会设置 Secure。

本轮未对真实反向代理、证书、HSTS 或公网链路进行部署验收。

**WireGuard / 私有网络部署：**没有“内网免登录”模式。认证模式只接受回环 HTTP 或准确的 HTTPS Origin，因此用隧道内 IP 直接访问 `http://10.x.x.x:5002` 会被拒绝；`local` 模式又强制绑定 `127.0.0.1`。内网同样需要给入口配置域名与 HTTPS（可以是仅在隧道内解析的域名），并配置对应的 `--origin` / `--rp-id`，使用 Passkey 登录。这是有意的取舍：免登录后，任何能连到端口的设备都等同于所有者，且无法在应用内撤销单个设备。

## 4. 第一把凭据：客户端生成，服务器文件权限授信

不能由首个访客自动成为所有者。推荐在最终使用的站点 Origin 上完成：

1. 用认证模式启动目标实例，访问该站点。
2. 在登录页底部的小字链接中点击“这是新设备？”（登录页主按钮是“使用 Passkey 登录”，首次准备时不需要点它）。
3. 填写凭据名称，点击“创建 Passkey”完成证明；需要 A 或 B 时，先展开“更多方式（浏览器密钥 / 私钥文件）”。创建候选不会放行任何业务 API。
4. 下载**公钥登记包**，通过可信渠道传至服务器；不要传私钥文件。
5. 使用服务器终端，核对包的指纹后执行：

```powershell
python -m server.auth_keys --file ".nyaliv3/authorized_keys.json" --state ".nyaliv3/auth.sqlite3" add --package "path/to/nyaliv3-public-enrollment.json"
```

6. 回到同一 Origin，使用“使用 Passkey 登录”；若授信的是 A 或 B，点击“其他登录方式”后选择对应方式。CLI 授信不会自动替候选端创建会话。

候选有效期 10 分钟，包必须对应**同一实例状态库里已完成证明且未批准的记录**；仅自行拼一个 JSON 不能经此接口授信。过期或重复批准会被拒绝，需重新登记。

公钥文件尚不存在时，公开 status 可以引导 CSRF 与候选生成，受保护接口仍失败关闭。已有但损坏的文件则连 status 也返回配置故障，不能靠候选入口覆盖坏文件。

### 三种方式

| 方式 | 保存位置与操作 | 重要限制 |
| --- | --- | --- |
| C：Passkey / 安全密钥 | 系统认证器或密码管理器；登录页以主按钮“使用 Passkey 登录”突出显示，其余方式收在“其他登录方式”小字链接里 | 允许同步，一条凭据不等于单台设备；依赖 RP ID / Origin / 用户验证支持。当前地址不支持时主按钮置灰，并自动展开“其他登录方式” |
| A：本浏览器独立密钥 | IndexedDB 保存不可导出 P-256 私钥 | 清理站点数据可能永久丢失；不可导出不等于硬件保护或抗同源恶意脚本 |
| B：加密私钥文件 | 客户端生成下载或本地选择、解锁、签名 | 私钥及口令不上传；用户须自行备份；不支持任意 SSH / RSA / Ed25519 文件 |

C 创建后还会请求一次新凭据的签名断言：`registration → assertion → proved`。这是为了让 `fmt:none` 登记也有独立的私钥持有证明，不代表服务端验证了认证器型号或真实生物识别。

B 支持范围明确限定为：

- P-256，PEM `ENCRYPTED PRIVATE KEY`，PKCS#8 v1。
- PBES2、PBKDF2-HMAC-SHA256、AES-256-CBC。
- salt 16–64 字节，迭代 100000–2000000，文件最大 64 KiB。
- 内置生成器使用 600000 次迭代，新口令至少 12 字符；不支持明文私钥和 OpenSSH 格式。

文件由客户端使用标准 WebCrypto 加解密；ASN.1 仅做有限格式的严格编码/解析，不自行实现密码算法。与标准 OpenSSL 的解密互操作已测试。

## 5. 设置：凭据与会话分开

打开顶栏模式标识，或“设置 → 登录与安全”。页面版式与其他设置页一致（标题区、卡片、圆角按钮），自上而下分四块：

1. **登录凭据**：每个凭据一张卡片，显示名称、类型标签（Passkey / 浏览器·文件密钥）、添加时间和“正在使用”；可“重命名”或“撤销此凭据”，“查看完整标识”可展开凭据 ID 与指纹。只剩一条凭据时撤销按钮置灰；网页禁止删除最后一条有效凭据，CLI 也保留这一防误操作护栏。“添加新凭据”展开创建区：填写名称后点“创建 Passkey”，浏览器密钥与私钥文件在“更多方式”里。
2. **批准其他设备**：新设备在登录页点“这是新设备？”创建请求后，在这里粘贴配对链接/登记包、导入 JSON、识别 QR 图片或扫码，核对指纹并勾选后批准。批准前经可信渠道核对站点地址、名称和完整指纹；知道配对码本身不是授权。QR 只有公开的实例链接、候选 ID 和指纹，不包含候选 token 或私钥。
3. **已登录的设备**：每次登录一条会话，标注“当前设备”和最近活动时间；可“撤销此会话”，当前会话为“退出当前设备”。
4. **当前会话**：“重新认证（5 分钟有效）”“退出当前登录”“刷新安全信息”；“高级”折叠区包含凭据列表 revision（并发修改保护）和“仅删除此浏览器保存的 A 密钥”。单独删除浏览器里的 A 私钥不会撤销服务器公钥或现有会话，界面有明确警告。

本地模式会在页首显示黄色提示：不需要登录、不创建登录会话，但可以先为将来的认证模式准备凭据。

重新认证弹层沿用登录页版式：当前会话由 Passkey 建立时主按钮为“使用 Passkey 验证”；由 A/B 建立时不强推 Passkey，自动展开“其他验证方式”并预选当前浏览器密钥。

摄像头仅在明确点击后打开；关闭/切换面板、锁定、切后台或离页时释放，单次 2 分钟自动停止。没有摄像头支持时可使用图片识别或粘贴登记包。实际摄像头与手机权限体验仍需实机验收。

### 会话规则

- 最长 30 天，连续无活动 7 天失效。
- 只读轮询与流 ping 不刷新闲置时间；前台真实输入事件才触发有频率限制的 activity。
- 凭据 CRUD 和会话撤销需要最近 5 分钟完成当前凭据的再次认证；首次登录也满足近期认证窗口。
- A/B 再签名只证明持有密钥，不宣称等同指纹/本人在场。
- 撤销单次会话后，持有受信凭据仍能再次登录；永久阻止该凭据需撤销它。
- 删除凭据会撤销其全部会话。同步 Passkey 的其他副本也会失去该凭据的登录资格。

撤销、退出或过期只停止访问/订阅，**不自动取消已提交任务**；其他受信客户端可以接管持久会话。已发生的文件修改和外部请求无法回滚。

流在补播/逐条输出前检查，空闲等待检查间隔为 1 秒；锁/数据库超时会失败关闭。这是检查周期，不是对网络交付或所有 I/O 争用承诺 1 秒硬实时。隔离测试覆盖正常环境空闲撤销的有界结束。

旧 API 不带 `conversation_id` 的请求在认证模式也由后台执行，但仍是不持久的旧用法。需要刷新恢复、跨客户端接管和取消的客户端应先创建会话并始终提交 `conversation_id`；不承诺恢复非持久请求的全部输出。

## 6. 公钥文件与恢复

```powershell
python -m server.auth_keys --file ".nyaliv3/authorized_keys.json" list
python -m server.auth_keys --file ".nyaliv3/authorized_keys.json" add --public-key "public.pem" --name laptop
python -m server.auth_keys --file ".nyaliv3/authorized_keys.json" rename CREDENTIAL_ID --name new-name
python -m server.auth_keys --file ".nyaliv3/authorized_keys.json" remove CREDENTIAL_ID
```

裸公钥仅支持 P-256 公钥 JWK 或单个 SPKI `PUBLIC KEY` PEM；此操作明确依赖服务器文件权限，不能当成未登录网络注册。公钥文件根结构为 `{ "version": 1, "credentials": [...] }`，不要把 CLI 的带 revision/fingerprint 展示输出直接覆盖回文件。

- 网页和 CLI 使用同一文件、revision 乐观锁、filelock 和原子 replace。
- 同公钥重新授信生成新的 grant_id；已撤销会话不能因删除重加而复活。
- 有效手工变更热加载；损坏、无法读取、重复字段或非法公钥在认证模式失败关闭，不沿用旧白名单。
- 本地模式业务不因该文件损坏而被锁死，但安全管理会报错，禁止用 CRUD 自动覆盖坏文件。
- 丢失全部私钥时，使用服务器文件权限补充新凭据。不设置密码后门，不自动开放首次注册。
- 若文件已损坏，应在服务器侧修复为合法结构再补钥；合法空名单会保持认证锁定，同时允许生成候选以人工恢复。

请为配置和状态库设置适当的 OS 权限并备份。不要通过恢复旧认证状态库来表达撤销，也不要把旧授信代次当成新授权。状态库丢失意味着旧会话、挑战和候选不可继续使用，应通过保留的公钥重新登录或登记，而非切换远程免认证。

边界：完全无视 advisory lock 的外部编辑器仍存在最终检查与 replace 之间的竞争窗口；两次观察之间删除再原样恢复完全相同字节不可观测。文件与 SQLite 也不能跨文件原子提交，崩溃后可能留下“已受信、候选显示未批准”，需核对恢复。需要可追踪撤销时优先用 API/CLI。

## 7. 原生/脚本客户端契约

当前已具备不透明 Bearer 会话与 P-256 挑战契约，为未来客户端预留；本轮没有实现手机应用本体。

- 明确携带 `X-Nyaliv3-Client: native`，不要同时发送浏览器 Origin、Cookie 或 Sec-Fetch-*。
- `/api/auth/challenge` 获取签名字节，`/verify` 成功返回 token。
- 后续 `Authorization: Bearer TOKEN`；token 存系统安全存储，不放 URL。
- P-256 接口签名为 **P1363 r||s 共 64 字节**；平台默认 DER 签名需要规范转换。
- 所有客户端都必须正确验证 HTTPS 的服务器身份。

原生 Passkey 的 Android 应用 Origin、应用/域名关联及 iOS entitlement/associated domains **未在本轮配置或实测**。当前 WebAuthn 严格匹配配置的 Web Origin，不能宣称已直接兼容所有原生 Passkey。独立前后端跨源浏览器部署也未开放；当前 Web UI 使用同源 Cookie，CORS 不开放。

认证状态用 SQLite 支持事务并发，不代表现有进程内 Runtime/pending 已改成完整多 worker 分布式系统。

## 8. 可复现验证

开发测试依赖：`python -m pip install -r requirements-test.txt`，并按需 `python -m playwright install chromium`。不需要将测试工具安装到正式部署容器。

```text
python -m compileall -q server tests
python -m pytest -q tests/test_auth_core.py tests/test_auth_integration.py
node --check server/static/js/auth-keys.js
node --check server/static/js/auth.js
node --check server/static/js/app.js
node --test tests/test_auth_keys.cjs
python tests/auth_browser_checks.py
```

截至 2026-11-30（界面改版后复测）：

- Python 隔离单元/集成：130 项通过；覆盖真实 P-256 与合成标准 WebAuthn、路由、媒体 GET/HEAD、一次消费、文件竞争、期限/撤销、Runtime 不断任务。
- Node：`tests/test_workbench_ui.cjs`、`test_retry_ui.cjs`、`test_auth_keys.cjs` 合计 68 项通过（其中密钥互操作为标准加密 PKCS#8 的独立 OpenSSL 解密、P1363 验签、错误口令/格式/边界、WebAuthn 序列化）。
- Chromium：实际 A 的 IndexedDB 存取/登记/登录，B 的本地解密/证明/登录且私钥与口令不在 HTTP body，虚拟 C 的双阶段证明/审批/登录，退出、撤销、草稿保留、不重发；本地安全设置、QR 图片本地识别、离线 NDJSON 和自托管 Markdown 渲染。脚本按新版界面操作：登录页断言主按钮“使用 Passkey 登录”可见、其他方式默认收起；创建候选走“这是新设备？”/“添加新凭据”→“更多方式”。重命名、撤销按钮的点击流程尚未纳入脚本。
- 截图：`tests/artifacts/auth-local-security.png`、`auth-local-mobile.png`（均已滚到面板顶部）、`auth-login.png`。

所有测试采用临时库与离线假引擎，不使用真实 API Key/模型，不启动正式 scheduler，不关闭当前 Agent 服务。

`python -m pip check` 另报告两个环境问题：`typer 0.25.1` 缺少 rich，`torch 2.12.1` 要求 setuptools<82 而环境为 84.0.0。本次未修改这些包，也未为消除告警擅自安装/降级；因此不能把整个共享 Python 环境宣称为依赖检查全绿。本次新增认证依赖及上述功能测试未报告相应冲突。

**尚未实机验证**：物理认证器/真实指纹、Passkey 跨设备同步、Android/iOS 浏览器与原生端、手机摄像头、真实 HTTPS 代理与证书、所有跨标签/上传/新标签媒体组合及多进程高负载。虚拟认证器通过不等于这些场景通过。

页面依赖固定自托管版本：marked 18.1.3、DOMPurify 3.4.17、jsQR 1.4.0；来源、包 SHA-512 与 JS SHA-256 记录在 `server/static/vendor/manifest.json`，许可证同时保留。本地化减少动态 CDN 供应链暴露，不代表已完成全面 XSS 审计或所有 CSP 加固。

已接受的安全边界仍然有效：单所有者全权；同权限 Agent/文件工具可能修改认证根与审计，不构成操作系统级隔离。
