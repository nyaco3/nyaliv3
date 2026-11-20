# 认证核心集成说明

本目录实现认证核心，已接入应用工厂、启动参数、Runtime 订阅和前端。运行指南见 `docs/authentication-usage.md`，接口见 `docs/authentication-contract.md`。软件回归通过不等于当前运行服务已经启用认证；本轮未重启或切换该服务。

## 公开 Python 接口

```python
from server.auth import AuthConfig, install_auth

config = AuthConfig(
    mode="authenticated",               # 或 local
    origins=("https://agent.example",),   # 准确的公开 Origin；不信任转发头
    rp_id="agent.example",
    key_file="/instance/authorized_keys.json",
    state_file="/instance/auth.sqlite3",
)
config = AuthConfig.normalize(config)     # 幂等；也接受 mapping 或 None
service = install_auth(app, config)       # config=None 使用本地默认配置
assert app.extensions["nyaliv3_auth"] is service

# 在请求线程、响应开始前捕获：
access_check = service.capture_stream_check()
# 之后无 Flask 请求上下文也能调用：
segment = access_check()  # None 或 {type:'auth_required', code, status, content}
```

签名：

- `AuthConfig.normalize(config: AuthConfig | Mapping | None = None, *, port: int | None = None) -> AuthConfig` 同时支持 `AuthConfig.normalize(config)` 和实例 `config.normalize()`；后者返回原实例，不会误将 authenticated 降为 local。`port` 只在未显式提供 origins 的 mapping/None 输入上生成对应端口的两个回环 origins；不改写已有 AuthConfig。拒绝未知字段/无效类型，不静默退回 local。无文件创建和数据库初始化副作用。
- `install_auth(app, config: AuthConfig | Mapping | None = None) -> AuthService`，重复安装拒绝；须在首个请求之前调用。
- `AuthService.capture_stream_check() -> Callable[[], dict | None]`。调用方须在等待事件时最多间隔 1 秒检查、补播及逐项输出前检查。失败后只结束该订阅，不能取消 Run/后台任务。本地模式返回恒允许闭包，不需请求上下文。

`install_auth` 安装统一 before_request 和 `/api/auth` 蓝图，保护**所有非公开端点**，不限于 `/api`。唯一页面公开入口为 `web.index` GET/HEAD；公开静态资源为 `web.static` 的 `.css`/`.js` 及 `http.PUBLIC_SHELL_ASSETS` 中明确列举的固定字体/manifest/登录壳装饰文件；不豁免任意图片或数据路径。认证公开端点严格按 endpoint + method 枚举，不使用前缀豁免。

认证 before_request 被放在应用级列表首位，早于旧钩子的提前返回；认证 after_request 被放在应用级列表首位，按 Flask 逆序执行规则最后清理 CORS/缓存头。业务层通配 CORS 已移除，旧 allow_cors 工厂参数仅保留签名兼容、不再启用通配头；也应避免代理在 Flask 之外重新加入它。

## 传输与来源

- 浏览器：GET status 引导 HttpOnly CSRF Cookie；所有非安全方法必须有准确 Origin 和 `X-CSRF-Token`。会话使用 HttpOnly/SameSite=Strict Cookie，HTTPS 使用 Secure 和 `__Host-` 前缀。回环 HTTP 使用独立名称。
- 原生：`X-Nyaliv3-Client: native`，无 Origin、无任何 `Sec-Fetch-*`、无 Cookie；登录返回 `token`，后续带 Bearer。此 header 不能用于绕过浏览器 Origin 检查。
- Host 必须与配置的某个 Origin authority 精确匹配；代理应保留公开 Host，不依靠 `X-Forwarded-*`。同一个 authority 不允许同时配置两种 scheme，以免代理后的 Cookie 身份有歧义。
- Origin 使用 ASCII/IDNA 主机名或标准 IP，拒绝控制字符、反斜杠、百分号、尾点、无效 DNS 标签、空/越界端口、查询和片段。跨站 Fetch Metadata 拒绝，不开放 CORS。
- 所有响应 no-store。反向代理仍应配置 TLS、后端端口访问限制、请求体、连接数和边缘速率限制；核心不把客户端转发的 IP 当作可信限流来源。
- **首次引导：**公钥文件尚不存在时，公开 status 仍返回 200、authenticated=false、session_id=null 及正常 CSRF 引导字段；否则浏览器无法生成首把候选包。它不创建公钥文件、不产生会话，也不开放业务或审批。受保护请求/登录挑战仍因缺失文件返回 503；已有但损坏的文件在 status 也返回 503。已观察到文件删除时，同步空信任集会持久撤销旧会话。

## 数据与时间边界

- 独立 sqlite3，WAL、busy_timeout=5000、短连接、BEGIN IMMEDIATE；不使用业务数据库。所有权威文件写入者的锁顺序是 KeyStore 文件锁 → SQLite 写事务。
- 会话令牌及候选秘密只存 SHA-256 摘要。会话绝对 30 天、闲置 7 天；仅显式 activity 更新闲置时间，30 秒内重复更新不写入。近期认证窗口 5 分钟，不更新绝对过期和闲置时间。
- 挑战 120 秒，候选 600 秒；WebAuthn 登记后的独立 assertion 挑战为 120 秒且不超过候选原始截止时间。每个阶段均在验证前原子消费，只允许一次尝试；失败需要重新创建候选，不能复用旧签名字节。缺失/错误候选 token 不消费他人的阶段。
- 未消费挑战上限 2000、挑战总记录 4000；候选上限 200（pending、registered、proved，含注册/断言验证处理中）、候选总记录 2000；活跃会话 2048、会话总记录 8192；受信凭据上限 256。达到总容量只回收已使用/失效挑战、失败/过期候选及已撤销/过期/闲置会话，不驱逐活跃授权。
- 认证 JSON 请求不超过 64 KiB、公钥文件不超过 1 MiB。JSON 严格 UTF-8，拒绝 BOM、UTF-16/32、重复键、非有限数字和未配对代理码点。ID、base64url、协议字段和 Python 标识符使用 ASCII；中文凭据名称允许，控制字符和不可见格式控制符拒绝。
- 每个认证端点均有每分钟来源限流及全局额度；默认全局 1000/分钟，单来源 challenge 30、verify 60、创建候选 10、证明 30、状态 120。超额计数独立提交；全局超额后不再给新来源分配行。反向代理场景未配置可信代理前，来源可能共同落在代理地址上，这是有意的保守行为。
- 清理每次只删除有限行；容量允许时，候选过期状态保留约一天，达到总容量时可提前回收；会话超过绝对过期一天后可清理，审计保留约最近 10000 条。回收已撤销记录后，原令牌仍因查无记录返回 401，不会恢复授权。
- 原生令牌、候选 token、完整请求和私钥不进入审计。SQLite 逻辑容量受限但不在请求中 VACUUM；物理数据库/WAL 大小与磁盘配额仍应监控。

## 唯一信任文件与兼容扩展

文件仍为 `{version:1, credentials:[...]}`。JSON 重复字段、未知凭据字段、无效点、公私钥混入、重复 credential ID 均拒绝。

每次请求/流检查实际重读并验证文件，不在文件异常时沿用最后一份名单。只有文件已验证且摘要相同，才跳过没有必要的 SQLite 信任同步写事务。会话仍逐次比对当前文件凭据身份、公钥及授信代次。

规范化条目在契约基础上增加可选 `grant_id`（公开随机授信代次）。API/CLI 每次加入都生成新代次，删除后重加同一公钥不能继承旧 session。手工旧条目没有该字段时兼容使用创建时间与身份摘要；观察到删除/替换仍永久撤销旧 session。仅改名称不撤销会话。

**不可观测边界：**任何只基于文件检查的实现，都不能检测到“外部编辑器在两次检查之间删除后原样恢复完全相同字节”的瞬时操作。需要撤销时应使用 API/CLI，或手工更新 `grant_id`/创建时间；不要恢复旧授信代次来表达新授权。

更新使用规范化绝对路径上的 filelock + revision 乐观锁 + 同目录临时文件 fsync/原子 replace，并在写前复查外部变更。所有协作写入者应使用同一锁；完全无视锁的外部编辑器仍有最终复查与 replace 之间的极小竞争窗口。

JSON 文件与 SQLite 无法组成真正的跨文件事务：批准持有文件锁和 DB 事务，先写入经过验证的候选公钥再提交审批状态。若在中间崩溃，可能出现“公钥已受信、候选仍显示 proved”；不会授信尚未通过登记验证的候选，也不会重复插入同凭据，但该状态需管理者核对恢复。

## WebAuthn 与签名

- P-256 ID 按契约固定 JWK 顺序 `{crv,kty,x,y}` 计算；签名字节来自服务器 payload，签名只收 P1363 `r||s` 64 字节，不接受 DER 替代。
- WebAuthn 使用 `webauthn` 标准库生成与验证；UV required、residentKey required、discoverable 登录不公开 allowCredentials 名单；严格校验 RP、准确 Origin、userHandle、clientData type/challenge，拒绝跨源 iframe 上下文。请求 credProps，返回明确非 resident 时拒绝。
- 支持显式配置的父域 RP ID 和多个准确 Origin；每个仪式仍绑定发起它的那个完整 Origin。不匹配 RP 的其他配置 Origin 可用 P-256，但 webauthn_available=false。IP 来源不宣称 WebAuthn 可用。父域必须同时符合浏览器的公共后缀规则；后端不自带 PSL 数据，也不在线查询。
- 算法白名单 ES256、RS256、EdDSA。同步凭据基于已验证的 device type 不强制全局单调 counter，单设备凭据保留库计数校验。已记录的 backup eligibility 不允许在后续断言中改变；手工预置且没有登记计数状态的 v1 条目，在第一次有效断言后学习该状态。
- 近期认证挑战绑定当前 session，并强制再次证明同一凭据；A/B 只证明私钥持有，不宣称证明用户在场。
- 候选不构成白名单；只有最终 `proved` 后返回包及 qrcode 生成的 SVG。二维码只有配置站点 URL + 候选 ID/指纹片段，没有候选 token。批准不会自动发 session，新设备必须另行登录。
- WebAuthn 无论 registration 的 attestation 格式是什么（包括 `fmt:none`），都必须再完成一次由刚登记凭据签名的标准 assertion，才能成为 `proved`。assertion 必须匹配登记的 raw ID、userHandle、RP、准确 Origin、UV 和固定 BE 状态；单设备 counter 从 registration 的已验证值继续检查。候选计数仅保存在候选 payload，批准后才写入正式 authenticator_state。
- **证明边界：**registration + assertion 提供候选私钥持有的密码学 PoP；不宣称证明认证器型号、硬件可信度或真实生物识别。`fmt:none` 仍没有认证器 attestation 信任链。

### 候选登记 HTTP 契约

P-256 保持 `create → prove → proved` 不变。WebAuthn 使用以下两阶段流程：

```text
POST /api/auth/enrollments
  {type:"webauthn", name:...}
  → {id, token, expires_in:600, publicKey:creation_options}

navigator.credentials.create({publicKey: creation_options})
POST /api/auth/enrollments/<id>/prove
  {token, response:registration_response}
  → {status:"registered", publicKey:request_options}

navigator.credentials.get({publicKey: request_options})
POST /api/auth/enrollments/<id>/assert
  {token, response:assertion_response}
  → {ok:true, status:"proved", package, fingerprint, pairing_url, qr_svg}
```

- `/assert` 仅按 `auth.enrollments_assert` + POST 精确加入 PUBLIC，仍经过 Host/Origin/CSRF/传输边界与限流；不需要已登录 session，但必须有该候选的 32 字节秘密 token。不能用别人的 token 或 Bearer session 代替它。
- `/prove` 验证 registration 并原子保存 credential、registration counter/BE 及新随机 32 字节 assertion challenge。返回的 request options 强制 `userVerification:"required"`，`allowCredentials` **恰好只有刚创建的 raw ID**；登录流程仍不暴露凭据列表。
- assertion challenge 由候选记录绑定其 ID、token 摘要、Origin、客户端 web/native 及截止时间，和原 registration challenge 不同。候选总寿命不续期；assertion 的截止为 `min(候选截止, 签发时间+120秒)`，options timeout 同步截短。
- 登记断言的 allowCredentials 已明确选定新凭据，按标准兼容 null/省略 userHandle；若提供则必须匹配。可发现凭据登录及再次认证仍严格核对注册 handle。该兼容不放松 ID、签名、挑战、RP/Origin 和 UV 校验。
- registration 和 assertion 各有一个跨连接/进程的原子消费者；先提交消费，再做密码学验证。伪造签名、错误上下文或其他校验失败后不可重用，重复或并发请求不会使成功中的那一次失效。验证进程崩溃也不重置已消费阶段；丢失 `/prove` 响应或取消仪式时应重新创建候选。
- `POST .../status {token}` 和受保护的候选详情在 `registered` 阶段只返回 `{status:"registered"}`，没有 package、指纹审批 URL 或 QR；API/CLI 均只能批准最终 `proved`。assertion 超时返回 expired；注册和断言处理中均计入候选容量。
- 复用既有 payload/status/proof_used，无表结构或 schema_version 迁移：WebAuthn `proof_used` 从 0（新建）→1（registration 已消费）→2（assertion 已消费）。升级前 registration-only 的未批准 WebAuthn `proved`（proof_used=1）按 expired 处理，须重新登记；已批准凭据和 P-256 候选不受影响。
- 新增 assertion 单来源限流为 30 次/分钟，全局额度与其他认证端点一致为 1000 次/分钟。

## 手工预置信任

仅在操作者明确调用 CLI 时读写目标文件；import 无文件或数据库初始化副作用。

```text
python -m server.auth_keys --file PATH list
python -m server.auth_keys --file PATH --state STATE add --package PACKAGE.json
python -m server.auth_keys --file PATH add --public-key PUBLIC.pem --name laptop
python -m server.auth_keys --file PATH rename ID --name new-name
python -m server.auth_keys --file PATH remove ID
```

`--state` 缺省为公钥文件同目录的 `auth.sqlite3`。候选包必须与该状态库中已验证、未过期、未批准的记录完全对应，不能仅凭一份自称已验证的 JSON 包授信。裸公钥只支持不含私钥字段的 P-256 JWK 或单个 SPKI PUBLIC KEY PEM；服务器不生成或读取客户端私钥。文件缺失允许首条预置；已有损坏文件不能被 CRUD 自动清空覆盖。API/CLI 删除最后一条均拒绝，不提供 `--allow-empty` 绕过开关。

## 验证状态

`tests/test_auth_core.py` 直接创建临时 Flask app 与临时文件，不调用生产 app 工厂/业务数据库。包含真实 P-256 签名及标准构造的合成 WebAuthn 数据，不是物理认证器或同步设备实测。

补充覆盖：normalize/端口/多 Origin/父域 RP、首把凭据浏览器 CSRF 引导、钩子提前返回与 CORS 顺序、严格 UTF-8/ASCII、持久撤销/原授信文件恢复、原子 replace 失败/外部 revision 变化、CLI 最后一把保护、状态硬容量与清理、全局限流计数提交、WebAuthn BE 稳定性/单设备 counter/手工预置兼容/同凭据 reauth。候选新增覆盖：`fmt:none` 只到 registered、raw ID 精确 allowCredentials、API/CLI 拒绝提前审批、真签名产生完整 package/QR、签名/handle/RP/Origin/UV/BE/count 等伪造后不可重试、候选/token/客户端隔离、双阶段并发及重放、assertion/候选双重截止、注册中容量、旧 registration-only 候选拒绝，以及 P-256 原流程兼容。

主代理已统一运行 Python 语法、隔离 pytest、Node 密钥互操作和独立 Chromium 浏览器验收；结果与可复现命令见 `docs/authentication-usage.md`。浏览器覆盖 A/B 与虚拟 C、二维码图片解码和恢复流程，不代表物理认证器、手机摄像头、同步 Passkey 或真实代理通过。本轮未操作正式服务与真实认证数据。
