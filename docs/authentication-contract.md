# 认证实施契约 v1

> 2026-11-05：已在开发者最终确认的 `D:\Program Files\nyaliv3` 实现并完成软件回归。当前运行中的服务未重启、未切换模式。运行指引与测试范围见 `authentication-usage.md`；物理认证器、同步 Passkey 和真实代理仍待实机验收。

## 部署与信任

- 默认 `python -m server` 为 local，强制 127.0.0.1；authenticated 默认 0.0.0.0，可显式改为回环，不按请求来源豁免。
- 参数：`--mode local|authenticated`、`--host`、`--port`（优先于 PORT）、可重复 `--origin`、`--rp-id`、`--auth-keys`、`--auth-state`。local 非回环 host 拒绝启动；remote 必须配置准确的 origin。无转发头自动信任，不启用任意 ProxyFix。
- 缺省允许 origin 为本机 http://127.0.0.1:端口 和 http://localhost:端口；authenticated 远程 origin 仅接受 HTTPS。RP ID 默认取显式 HTTPS origin 的 hostname，否则 localhost。IP 上的 WebAuthn 不作保证。
- 公钥文件默认 `.nyaliv3/authorized_keys.json`；运行状态默认 `.nyaliv3/auth.sqlite3`。认证状态使用独立 sqlite3 WAL、busy_timeout、短连接/事务，不改变会话库。
- JSON 公钥文件：`{version:1, credentials:[...]}`。p256 条目含 `id,name,type:'p256',public_key:{kty:'EC',crv:'P-256',x,y},created_at`；webauthn 条目含 `id,name,type:'webauthn',credential_id,public_key,rp_id,user_handle,created_at`，其中 public_key 为 base64url COSE。不保存私钥；API/CLI 添加时另生成公开的随机 grant_id 表示授信代次。字段以服务端规范化为准。
- 信任列表有效变更热加载；损坏失败关闭（local 不依赖它）；文件摘要 revision 作为 CRUD 乐观锁，filelock + 原子 replace，禁止删除最后一条。所有 session 校验当前凭据的身份/公钥指纹；凭据删除/替换使旧会话持久撤销。

## 模块接口

新增 `server.auth.AuthConfig`，字段 `mode,origins,rp_id,key_file,state_file`；`install_auth(app, config)` 将服务存入 `app.extensions['nyaliv3_auth']`。config 可为 None（local 默认），也可在隔离测试中显式指定临时路径。

认证服务 `capture_stream_check()` 必须在请求线程调用，返回无请求上下文依赖的闭包。闭包返回 None 表示允许；否则返回 `{type:'auth_required',code,status,content}`。local 返回恒 None。不得调用任务 cancel。Runtime 接口增加可选 `access_check`，空闲等待检查间隔至多 1 秒，补播/逐条输出前也检查；失效段仅属于该订阅。该周期不包含锁/数据库 I/O 超时，不是对网络交付的硬实时保证。认证模式强制后台执行，包括无 conversation_id 的旧请求；旧非持久请求不承诺刷新恢复，需要接管的客户端必须使用持久 conversation_id。

## HTTP 与浏览器契约

- 所有业务 API 默认保护；精确公开下述 status、challenge、verify 和候选端专用端点，不能豁免整个 auth 前缀。登录页和 web.static 的 CSS/JS 公开，另仅枚举固定登录壳字体/manifest/装饰资源（见 PUBLIC_SHELL_ASSETS）；生成图片、任意静态数据不公开。
- 浏览器先 GET status 获取 HttpOnly SameSite=Strict CSRF Cookie 对应的 `csrf_token`，所有非安全方法带 `X-CSRF-Token`。会话 Cookie 为 HttpOnly/SameSite=Strict，远程 HTTPS 使用 Secure。Cookie、状态及受保护响应 no-store。
- 原生调用显式 `X-Nyaliv3-Client: native`、无浏览器 Origin/Fetch Metadata，登录返回不透明 `token`，后续 Bearer，不使用 Cookie；不能通过该 header 绕过 Origin 检查。
- 校验配置的 Host 与完整 Origin；拒绝跨站 Fetch Metadata；不返回通配 CORS。没有 Origin 的本机 CLI 可以使用明确的 native header，不能默认接受跨站表单。
- 会话 30 天绝对有效、7 天无活动失效。仅前台动作通过受保护 POST `/api/auth/activity` 更新闲置时间，不把 GET/轮询/保活记为活动；调用 activity 本身不延长绝对期限。敏感 CRUD/会话撤销需最近 5 分钟完成认证（local 不适用）。
- 错误 JSON `{error:中文说明,code:机器码}`；401 未登录/过期/撤销；403 csrf/origin/reauth_required；409 revision_conflict/last_credential；429 limited；503 auth_config_unavailable。开始流以后发 auth_required NDJSON 再结束该订阅。

## 公开及受保护端点

所有路径相对于 `/api/auth`，POST 为 application/json：

1. GET `/status` -> `{mode,authenticated,csrf_token,session_id,rp_id,origin,webauthn_available}`。不暴露公钥名单和私有路径；local authenticated=true（表示可直接使用），不制造假会话。认证模式公钥文件尚不存在时返回 200/未登录，以允许首把候选的 CSRF 引导；业务与审批仍失败关闭，已有损坏文件则返回 503。
2. POST `/challenge` `{purpose:'login'|'reauth',type:'p256'|'webauthn',credential_id?}` -> p256 `{id,payload,expires_in}`；payload 是 base64url 的固定用途签名字节，客户端签原始字节；webauthn `{id,publicKey,expires_in}`，标准 request options 的 challenge/ID 均 base64url。reauth 必须当前会话存在且同一凭据再次证明。
3. POST `/verify` `{challenge_id,credential_id,signature}`（p256 P1363 r||s 64 字节）或 `{challenge_id,response}`（标准 WebAuthn assertion JSON）-> `{ok:true,authenticated:true,session_id,token?}`。原子消费挑战；WebAuthn 验证 UV，使用 discoverable credentials，不列出全部 credential IDs。错误统一，防枚举。
4. POST `/logout` -> `{ok:true}`，撤销当前 session，清 Cookie。
5. POST `/activity` -> `{ok:true}`；有界频率更新。
6. GET `/credentials` -> `{revision,credentials:[规范化条目+fingerprint]}`；POST `/credentials` `{expected_revision,enrollment_id,name}` 批准已完成持有证明的候选；PATCH `/credentials/<id>` `{expected_revision,name}`；DELETE 同路径 `{expected_revision}`。敏感操作检查近期认证与 revision。禁止从未经证明的任意请求直接加入密钥。
7. GET `/sessions` -> `{sessions:[{id,credential_id,credential_name,created_at,last_active_at,expires_at,current}]}`；DELETE `/sessions/<id>`。敏感操作近期认证；不要暴露令牌或哈希。
8. POST `/enrollments`（候选端公开）`{type:'p256'|'webauthn',name,public_key?}` -> `{id,token,expires_in,payload? ,publicKey?}`。P256 payload 绑定候选 key/id/实例；WebAuthn 为 registration options，UV required、residentKey required、随机单所有者 user handle。候选限流/容量/过期（建议 10 分钟），token 是候选端秘密，不能放 QR 或 URL。
9. POST `/enrollments/<id>/prove`（公开但需候选 token）：P-256 `{token,signature}` -> `{ok:true,status:'proved',package,fingerprint,pairing_url,qr_svg}`；WebAuthn `{token,response:registration}` -> `{status:'registered',publicKey:request_options}`，此时不能审批，也没有 package/QR。
10. POST `/enrollments/<id>/assert`（公开但需候选 token，仅 WebAuthn）`{token,response:assertion}` -> 完成真实签名验证后返回 `{ok:true,status:'proved',package,fingerprint,pairing_url,qr_svg}`。allowCredentials 仅绑定刚登记的凭据、UV required、随机新挑战；截止为候选有效期与 120 秒二者较早值。两个证明阶段均原子消费，失败不能复用。选定 ID 的登记断言允许 null/省略 userHandle，提供时须匹配；可发现凭据登录/再次认证仍要求正确 userHandle。
11. POST `/enrollments/<id>/status`（候选 token）`{token}` -> `{status:'pending'|'registered'|'proved'|'approved'|'expired',package?,fingerprint?,pairing_url?,qr_svg?}`；不自动发登录 session。只有 proved/approved 返回 package/QR；过程状态没有可审批凭据。
12. GET `/enrollments/<id>`（受保护审批者）-> 候选 public package + status，不能返回候选 token；POST `/credentials` 最终批准且一次消费。

QR 仅含准确配置的站点链接及片段 `#enroll=ID&fingerprint=...`，不含候选 token/私钥。package 含 `{version:1,enrollment_id,credential,fingerprint,expires_at}`。WebAuthn 即使 fmt:none 也必须完成 registration 后的独立 assertion 才可授信；不能把结构校验说成私钥持有证明。

首把凭据：候选端可生成 package，经服务器文件访问权限通过 `python -m server.auth_keys --file PATH add --package FILE` 手工授信；亦支持受信者自己准备 P256 公钥 JWK/PEM 的导入（具体 CLI 指引以最终实现为准）。服务器不生成客户端私钥。手工预置是可信操作，CLI 不伪装成网络自动批准。

## 前端集成

- 新增 `auth.js`，全局 `window.NyaliAuth`，至少提供 `ready():Promise`、`fetch(input,init)`、`blocked()`、`openSecurity()`、`handleStreamEvent(item):boolean`。不覆盖原生全局 fetch；app.js 内部声明 `const fetch=(...args)=>window.NyaliAuth.fetch(...args)` 统一接入。
- NyaliAuth.fetch 使用原始 window.fetch，只给同源 API 请求增加 csrf；401/配置故障/流 auth_required 弹登录/故障门控并中断已登记客户端订阅，严禁自动重发 POST。同源媒体依靠 Cookie。公开 auth 请求可从登录 UI 独立调用。
- init 在业务读写前 await ready；bindEvents 只绑定一次；所有自动重连/轮询/最终同步循环在 blocked 时停止。重新登录仅恢复只读状态，最简单可保留草稿后刷新，不自动重发。
- 设置面板增加 security；auth UI 挂载到 `#auth-root`、`#auth-security-panel`，`#auth-mode-badge` 显示模式。以已有产品配色为准，不引入外部资源。
- A：IndexedDB CryptoKeyPair，P256 私钥不可导出、公钥可导出，存 id/公钥；凭据 id 取已证明 package 的 credential.id。B：标准 encrypted PKCS#8 PEM（PBES2/PBKDF2-HMAC-SHA256/AES-256-CBC，有限 DER 严格解析、迭代范围、WebCrypto），支持客户端生成并下载加密文件与登记；服务端无需处理私钥。
- C：用标准 WebAuthn serialization，处理不可用/用户取消。登录优先 C。B 的登录使用从公钥推导出的稳定 credential id（见下条）。
- P256 credential.id = `p256-` + base64url(SHA256(UTF8(JSON.stringify({crv:'P-256',kty:'EC',x,y}))))；后端采用同顺序紧凑 JSON。避免 B 额外保存 id。webauthn id 由服务端生成并通过 raw credential_id 查找。
- 配对可复制/导入 package，也可扫描 QR；需核对指纹。扫描应本地处理，推荐自托管固定版本 jsQR，getUserMedia 只在显式点击触发，关闭时释放轨道；不支持摄像头时保留图片/粘贴入口。
- auth ready 前可显示公开登录资源，不启动业务 fetch。私钥与密码绝不发送、日志或明文持久存储。

## 验证与交付记录

截至 2026-11-05：130 项 Python 隔离测试、6 项 Node 密钥互操作测试通过；Chromium 隔离浏览器已跑通 A、B、虚拟 C 双阶段登记/登录、扫码图片解码、敏感审批、撤销锁屏与草稿保留，以及离线 NDJSON/自托管 Markdown。命令及截图见 `authentication-usage.md`。

未验证物理认证器/真实生物识别/跨设备同步、手机摄像头、iOS/Android 兼容、真实代理和全组合高负载；原生 Passkey 应用 Origin/域名关联未配置。没有修改真实密钥配置，没有停止或重启当前服务。
