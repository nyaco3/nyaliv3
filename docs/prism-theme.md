# PRiSM 主题设计规范 v2 · 晴空（Dreamy Sky）

> 适用文件：`server/static/css/prism.css`（主体）、`server/templates/index.html` 中的天空层（`<!-- prism-sky -->` 标记之间）、
> `server/static/css/personalization.css`（设置页缩略图）、`server/static/img/prism/`（贴图）。
> PRiSM 指 **maimai DX PRiSM / PRiSM PLUS** 版本主题。剧情设定（棱镜塔等）不在界面里体现。

## 0. 为什么有 v2

v1「分光」（commit `11d097b`）把“棱镜”做成了字面意义的几何：不透明白色晶面加硬切角。结果偏冷、偏硬，**丢掉了梦幻与透明**。
动效又只放在欢迎页，而且太克制，用户几乎看不到。v2 的修正方向：

| v1 | v2 |
| --- | --- |
| 不透明白晶面、硬切角 | 半透明磨砂玻璃、柔和大圆角，能透出背后流动的天空 |
| 光谱只在切角 | 棱镜以**光**的形式出现：虹彩高光、扫过的光泽、彩虹渐变强调 |
| 天空只是静态背景图 | 全局**动态天空**（参考 PRiSM PLUS 官网背景），所有视图都能看到 |
| 动效只在欢迎页 | 环境动效常驻，交互动效有反馈 |

## 1. 主题论点

整个界面是一片会动的 PRiSM 晴空。从下往上依次是云海、桃粉、淡紫、天蓝、薄荷；空中有极光、浮云、切面月亮、星屑和流星。
界面组件是漂在这片天空里的磨砂玻璃：轻、透、亮，边缘带一圈虹彩反光。阅读区的玻璃更厚，保证文字清楚；装饰性的区域可以更透。

关键词：**梦幻、透明、轻盈、晴朗、虹彩**。避免：冷硬几何、大面积纯白不透明块、深色重描边、廉价的高饱和霓虹。

## 2. 色板

天空（取自参考 `lib/site.css`，自下而上）：

- 外框：`linear-gradient(0deg, #45c7e3, #7dc0fd 10%, #d3a1ff 25%, #ff99c0 50%, #d3a1ff 75%, #7dc0fd 90%, #45c7e3)`
- 天窗：`linear-gradient(0deg, #fff 14%, #ffd5cf 24%, #ffd5cf 46%, #ffc5d5 56%, #eaabff 67%, #72bcfe 85%, #65f2df 95%)`

界面：

| 名称 | 值 | 用途 |
| --- | --- | --- |
| Ink | `#16205c` | 正文、标题（沙箱 `--viz-text` 亦为此值，测试锁定） |
| Navy | `#1b2e7a` | 强调描边、选中态 |
| Mute | `#4f5a84` | 次要文字 |
| 强调色 | 青 `#45c7e3`、天蓝 `#7dc0fd`、淡紫 `#d3a1ff`、粉 `#ff99c0`、桃 `#ffd5cf`、薄荷 `#65f2df` | 虹彩边、光泽、进度、选中标记 |
| 玻璃 | 白色，不透明度见 §4 | 面板 |

宿主 token（cream / brown / mint / pink / yellow / coral）仍然整体重映射到冷色系，`mint-*` 表示“交互”而不是“成功”。
`--mint-300` 与白字的对比度要 ≥ 4.5。危险色 `--coral` 只用于真实的错误、拒绝和删除。

## 3. 天空层（全局）

### 3.1 DOM

天空层是 `index.html` 里 `<!-- prism-sky -->` 与 `<!-- /prism-sky -->` 之间的一个静态块，类名统一用 `psky-` 前缀。
它默认 `display: none`，只在 `:root[data-theme="prism"]` 下显示（这是 prism.css 里唯一一条不以主题选择器开头的规则）。
定位：`position: fixed; inset: 0; z-index: 0; pointer-events: none; overflow: hidden;`。宿主 `.app` 是 `position: relative; z-index: 1`，天空自然垫在下面。

```
.psky                        外框渐变（相当于参考的 .maiDecorationBg）
├─ .psky-window              圆角天窗：天空渐变（.background-layer）
│  ├─ .psky-pattern          点阵 sparkles.png，overlay 混合
│  ├─ .psky-aurora ×2        -back / -front
│  ├─ .psky-cloud ×6         -back-left/-back-center/-back-right/-front-left/-front-center/-front-right
│  ├─ .psky-moon
│  ├─ .psky-meteor ×3        -1/-2/-3；::before 画尾，::after 画头
│  ├─ .psky-rainbow
│  └─ .psky-seabed           底部云海
└─ .psky-shines              星屑 bg_shines + 6 个独立闪光
   └─ .psky-shine ×6         -diamond-pink/-diamond-yellow/-diamond-white/-star-white/-star-pink/-star-yellow
```

外框是否露出、露出多宽由实现决定：桌面建议 6–10px 加圆角天窗，窄屏可以不露。

### 3.2 动画

可以参考并改写参考 `site.css` 的写法（MIT 许可）。

| 层 | 动画 |
| --- | --- |
| 点阵 | 缓慢平移（用 transform 移动一个超尺寸元素，不要动画 background-position） |
| 闪光 | 菱形横向翻转闪烁、星芒旋转并淡入淡出，各自错开相位 |
| 极光 | 前后两层横向缓慢漂移并淡入淡出，周期 60–120s |
| 云 | 前后两组缓慢横移并淡入淡出，周期 30–60s，彼此错开 |
| 月亮 | 轻微摆动 |
| 流星 | 3 颗错开出现，每颗约 1.5–2s 划过，整体周期 8–16s；同一时刻最多一颗 |
| 彩虹 | 进入页面时用 clip-path 从左到右画出（参考 `@keyframes rainbow`），之后保持不动 |

**性能**：只动画 `transform` 和 `opacity`；`will-change` 只给真正在动的层；不要动画 `filter`、`backdrop-filter`、`box-shadow` 或大面积的 `background-position`；持续动画的元素控制在 16 个以内。

**减弱动效**：`prefers-reduced-motion: reduce` 时天空全部静止，但静止的构图仍然完整好看（极光、云、月亮、彩虹都在位）。

## 4. 玻璃（面板）

- 磨砂：`backdrop-filter: blur(16–22px) saturate(1.3–1.6)`。
- 不透明度：阅读面（会话 `.thread`、输入台、弹窗、浮层）用白色 .72–.84；侧栏、Agent 卡、角色卡用 .5–.68。最终数值以实测对比度为准：正文在背后最亮和最暗的天空处都要 ≥ 7:1，次要文字 ≥ 4.5:1。
- 边缘：1px 半透明白色内描边，顶部和左上有一道白色高光，外侧是柔和的粉 / 蓝光晕阴影。“棱镜”只体现在一圈极淡的虹彩反光上，可以在 hover 时增强。
- 形状：大面板圆角 20–28px，柔和。不再用 `corner-shape` 硬切角，只在 maimai 语义的小徽章上保留 HOLD 形（判定徽章、标签）。
- `prefers-reduced-transparency: reduce` 时，玻璃改为几乎不透明（≥ .94），并去掉模糊。
- 欢迎态（`.thread:has(.empty:not(.hidden))`）可以让会话面板的玻璃变清透，直接露出背后的天空，当作主视觉。

## 5. maimai DX 设定映射

| 设定 | 色值 | 界面映射 |
| --- | --- | --- |
| 判定 CRITICAL PERFECT（金黄） | 底 `linear-gradient(#fff3b0, #ffd23f)`，线 `#c08f0c`，字 `#3f2c00` | 工具调用成功徽章；工具详情“执行完成”；成功勾 ✓ 用暗金 `#8a6400` |
| 判定 PERFECT（橙） | `#ffa53d` | 暂无对应语义，不使用 |
| 判定 GREAT（粉） | `#ff7eb3` | 暂无对应语义，不使用 |
| 判定 GOOD（绿） | `#49c97e` | 暂无对应语义，不使用 |
| 判定 MISS（灰） | 底 `linear-gradient(#f4f5f9, #dfe2ea)`，线 `#8e94a8`，字 `#454a5e` | 工具调用失败徽章与失败胶囊、失败结果文字；工具详情“执行失败” |
| 难度 Easy → UTAGE | 见 `extras.css`（已有，测试锁定） | 顶栏思考强度；子代理强度徽章 `.subagent-effort[data-effort]` 同色 |
| Slide | 青色 + Navy 双箭头 | 发送键 |
| HOLD 音符 | 两端斜切的长条 | 判定徽章、标签类小胶囊 |

判定文案必须是 `CRITICAL PERFECT`。成功不使用绿色，因为绿色在 maimai 里代表 GOOD。
子代理强度键与难度的对应：`none`=Easy、`minimal`=Basic、`low`=Advanced、`medium`=Expert、`high`=Master、`xhigh`=Re: Master、`max`=Strong、`ultra`=UTAGE。

游戏内 UI 可借鉴的元素（参考 `E:\Python\maiyan-website\references\游戏内*.jpg`）：

- 白色半透明圆角横幅，配粉青渐变描边。
- 两端为六边形的标题条，例如 INFORMATION。
- 粉 / 紫 / 橙的斜向 `»»»` 箭头条纹。
- 青色像素马赛克。
- 结算画面的全息彩虹底，以及彩虹铬字。

## 6. 字体

- 中文展示字体沿用 `--font-display`（站酷快乐体），只用于欢迎标题、Agent 名和顶栏标题。
- 拉丁展示字体：`Bahnschrift, "DIN Alternate", "Roboto Condensed", "Arial Narrow", system-ui, sans-serif`，用于 PRiSM 标、判定徽章、轮次和小标签。
- 正文：`system-ui, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif`。

## 7. 贴图

所有贴图来自开源项目 maimaiDX-Prism-Plus-Background（Mari2233，MIT，许可证见 `server/static/img/prism/LICENSE`），按原目录结构放在 `server/static/img/prism/` 下：

- 原有：`moon.png`、`sparkles.png`（即 bg_pattern）、`pc|sp/aurora.png`、`pc|sp/bg_shines.png`、`pc|sp/rainbow.png`、`pc/cloud/rainbow_bottom.png`、`sp/rainbow_bottom.png`、`shine/star_yellow.png`、`shooting_star/{head,tail}_pink.png`。
- v2 新增：`pc/cloud/{back,front}_{left,center,right}.png`、`shine/{diamond_pink,diamond_white,diamond_yellow,star_pink,star_white}.png`、`shooting_star/{head,tail}{,_green}.png`、`sp/{bottom_clouds,rainbow_back}.png`。

窄屏（≤ 760px）切换到 `sp/` 版本，元素的尺寸和数量也相应缩减（参考 `site.css` 的移动端分支）。

## 8. 必须保留的功能约束（测试锁定）

- 所有主题规则以 `:root[data-theme="prism"]` 开头（天空层的默认隐藏规则除外）。不改 `style.css`、`workbench.css`、`cloudbell.css`、`extras.css`。
- 调色 token 写在 `:root[data-theme="prism"] body > :where(:not(#auth-root, .skip-link))` 上，登录遮罩不受主题影响。
- 桌面（≥ 761px）：输入台宽度与 `#thread` 一致（±1px）；未展开时高度为 `clamp(8.5rem, 22dvh, 14rem)`，至少能显示 4 行。
- 窄屏：`.shell { grid-template-rows: max-content minmax(min(76dvh, 40rem), 1fr) max-content; overflow-y: auto; }`；设置页无横向溢出；天空层不能制造任何滚动。
- 判定：`.tool-chip[data-prism-verdict=success|fail] .prism-tool-verdict::after` 必须有内容；`.tool-result-mark` 在 PRiSM 下隐藏。
- 进行中待办 `.wb-todo-list .todo-in_progress .todo-mark`：减弱动效时 `animation-name: none`，否则不为 none；`opacity: 1`；对比度 ≥ 4.5。
- 思考强度控件 `#effortCtl/#effortName/#effortPop` 的颜色由 `extras.css` 决定，不得覆盖。
- `forced-colors: active` 时隐藏天空层；面板边框回落为 `CanvasText`；`.btn-send::after` 用 `ButtonText`。

## 9. 组件细节

- **天空**：外框露 8px（窄屏 0），天窗圆角 26px。持续动画 15 层：极光前 / 后层 100s / 120s 反向平移一个贴图周期（1541 / 1955px，透明度 .9↔.6、.42↔.72）；云 6 朵 32–56s，漂过自身宽度后淡出，负延迟错相；月亮 ±8° 摆动 9s（alternate）；流星 3 颗 12s 一轮，只在最后 15%（1.8s）划过，相位差 4s，整体转 28° 让轨迹放平，起点都在顶栏那道窗里；闪光 3 个动（菱形 scaleX 翻转 3.2s，两颗星芒旋转淡入淡出 3.6s / 4.4s）。
- **为守住 16 个持续动画的上限**：点阵（52px，窄屏 26px，overlay）和另外 3 个闪光保持静止；第 16 个是发送键呼吸。
- **彩虹与云海**：彩虹底边在 `--rb: 30%`，云海（rainbow_bottom）比它低 108px，正好压住彩虹脚。载入时裁剪多边形绕底边中点从左脚扫到右脚（1.6s），进入欢迎态换名重放；会话视图不透明度 .72，欢迎态为 1。
- **玻璃**：底色 `rgba(255,255,255,var(--glass-a))`，上面叠顶部高光（6.5rem 内渐隐）和左上粉、右下蓝两团角光；1px 白描边；内描边上白、左粉、右蓝、下紫（`--prism-rim`），悬停或聚焦时换更亮的 `--prism-rim-lit`；外侧是紫 + 蓝两层光晕。
- **玻璃数值**：会话 .76 / blur 22px；输入台 .8 / 22px；弹窗 .84 / 22px；浮层 .84 / 18px；侧栏 .6、Agent 卡 .62、角色卡 .64，均为 18px。圆角：会话 28、侧栏 26、弹窗 26、Agent 卡 24、输入台 24、角色卡 20、浮层 18（窄屏侧栏和会话为 22）。
- **顶栏**：不再磨砂，留作看天空的一道窗，月亮、闪光和流星都排在这里。只在品牌和控件两端垫白雾，底边是一条 1px 光谱细线；控件标签改为 Navy。
- **PRiSM 标**：彩虹铬字，上紫下粉，地平线 `#27339c`，白色描边由三层 0.6px drop-shadow 叠出。
- **新建对话**：全息底宝石按钮，圆角 18px；悬停时白色光泽 0.8s 扫过，右上的粉色星芒（star_pink）旋转放大一次。
- **会话项**：选中时是白玻璃（.84）加左缘 3px 竖向彩虹和光晕；悬挂图标改为四芒星，未选中淡紫，选中为彩虹渐变。运行中的会话沿宿主扫光轨道流过粉 / 紫 / 橙 `»»»` 条纹；等待输入时换成金色光带。
- **输入台**：聚焦时出现 1.5px 锥形虹彩光环，用 `@property --prism-spin` 每 12s 转一圈，只在聚焦时动。
- **Slide 发送键**：青色光泽胶囊，1.5px Navy 描边，Navy 双箭头。待机时 3.4s 呼吸（scale 1.05 / opacity .88）；悬停时停止呼吸，箭头 0.9s 流动。
- **HOLD 形**：用 `border-radius: 999px; corner-shape: bevel`，包括判定徽章、会话标签、子代理强度、工具详情状态、标签计数和 host-key。工具胶囊可能换行，所以用固定的 .9rem 圆角。
- **设置小标**：两端六边形的标题条，描边是青→紫→粉渐变。
- **判定**：成功为 CRITICAL PERFECT 金，失败为 MISS 灰，色值同 §5；状态更新时有 .36s 盖章动画。已完成待办的序号也用金色，不用绿色。进行中待办为 Slide 青，并有 2.4s 一次的双拍心跳（只用 transform）。
- **消息**：用户气泡是蓝→紫→粉的不透明渐变，圆角 20/20/6/20。轮次标签为“✦ 第 N 轮 »»»”。新消息用 .5s 淡入并上浮 12px。
- **欢迎态**：会话面板几乎全透明，去掉模糊；彩虹重画并全亮。标题用 Navy 加 2px 白色描边和淡紫投影。副标题是白色半透明横幅，配粉→紫→青渐变描边。
- **欢迎页角色卡**：依次浮入，间隔 70ms；悬停时出现虹彩边并有光泽扫过。原 `.empty::before` 彩虹徽记已去掉，避免与天空彩虹重复。
- **可访问性**：减弱动效时天空静止，保留一颗定格流星，入场动画全部取消。减弱透明度时玻璃为 .96，去掉模糊；强制颜色时隐藏天空和装饰伪元素。
- **对比度实测**：先隐藏文字，再取文字区域背景中最暗的 2% 像素；覆盖桌面和 390px，多个时刻取样。正文 ≥ 10.4:1，次要文字 ≥ 5.0:1。

## 10. 验收

- `node --test tests/test_tool_output_ui.cjs tests/test_workbench_ui.cjs tests/test_chat_detail_ui.cjs`
- 浏览器检查**每次都要用全新实例**：先运行 `python tests/personalization_browser_checks.py --serve --port 0 --info-file <f>`，再运行 `python tests/personalization_browser_checks.py --info-file <f> --screenshots`。`tests/effort_browser_checks.py --info-file <f>` 同理。effort 检查会往临时库里写入数据，所以不能和 personalization 检查共用同一个实例重复运行。
- 视觉验收要覆盖：桌面会话、欢迎页、工具详情弹窗、设置、窄屏 390px，以及动效开启时间隔几秒的两帧（确认天空在动）。
