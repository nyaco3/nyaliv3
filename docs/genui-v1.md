# GenUI v1 正文协议

## 1. 定位与接入

GenUI 是 **assistant 正文中的受限交互 DSL**，不是工具调用，不新增 tools schema，也不替代 `visualize` / App Block。适合小型试算、筛选、输入与图表联动；无需交互时使用普通 Markdown。

```text
ScenarioPrompt.build()
  → build_env_info(cwd, genui=enable_genui)（仅显式开启时附加 GENUI_SYSTEM_GUIDE）
  → assistant 原始 content / 原有 NDJSON 流
  → Web 正文分区 → 流结束 → 解析/解释 → 白名单 DOM 与 SVG
                              ↘ 单块错误 → 源码降级展示
用户可信事件 → 本地状态更新 / GenUI.issueNewTurn → 宿主正常发送路径
```

- `prompt/genui_guide.py` 集中维护公共引导；`build_env_info(cwd, *, genui=False)` 统一拼接，`ENV_INFO = build_env_info()` 不含引导。角色不逐一复制引导。
- **所有当前注册角色均不注入 GenUI 引导**。`ScenarioPrompt.enable_genui` 默认 `False`，需要时可在角色中显式设为 `True`，附加约 2.8k 字符的引导。该开关只影响新构建的提示词，不影响 Web 渲染器、历史 GenUI 块、工具 schema 或 `visualize` / App Block。
- 仅支持 GenUI v1 的 Web 宿主可以激活。提示词构建不探测宿主；启用引导时，不支持的宿主应输出普通 Markdown。
- 语法/预算以 `server/static/js/genui-language.js` 为准，组件属性还必须满足 `server/static/js/genui.js` 渲染器校验；使用两者交集。

## 2. 正文边界与流式处理

```genui
<genui version="1" id="budget">
<text>交互块内容</text>
</genui>
```

- 边界只允许 `version`、`id` 两个必填属性，属性值必须带引号；version 严格为 `1`。
- id 匹配 `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`，长度 1–64，同一条正文内唯一；不同正文可复用。id 不代表持久化状态键。
- 可与 Markdown 按原位置混排，多块互不共享状态；禁止嵌套 GenUI 边界。
- 流中仅分区/展示接收状态，不执行半成品；**正文完成后**才校验、激活完整有效块。流结束仍未闭合的边界为块级错误。
- 活动边界仅放顶层段落，可与普通段落文字行内混排；列表、引用、缩进代码中的边界保守地视为惰性源码，列表结束后用空行分隔再放顶层交互块。
- 合法代码围栏（反引号或波浪线）、行内代码、缩进代码和引用中的教学示例不激活。**介绍语法或展示模型应生成的源码时，必须放代码围栏**；需要实际交互时才移除围栏。本文所有示例均为教学源码。
- 分区扫描器会保护 body/表达式/属性字符串中的伪结束标签；这不代表 DSL 支持注释或任意 JavaScript。应避免不必要的边界字符串。

## 3. 状态和表达式

块顶部允许至多一个 `{@body …}`，无状态块可以省略。顶层只有 `const` 声明，必须以分号结束；hook 必须使用以下解构形式：

```text
{@body
  const [x,setX] = DIL.useState(5000);
  const chartData = [{label:'当前',value:x}];
  const [msg,setMsg] = DIL.useState('');
}
```

- 按声明顺序求值，只能引用已声明变量。每个挂载实例只初始化一次 hook；普通派生 const 随状态更新重算。
- 通过 setter 更新状态，支持 `setX(6000)` 或 `setX(n=>n+100)`。setter 只能在可信事件派发阶段执行，不得在初始化、派生计算、属性求值或渲染时调用。
- 状态是浏览器当前挂载实例的内存状态；刷新、切会话后重建并重置。没有服务端状态同步，不写数据库，不写浏览器存储。
- 事件成功后合并提交状态并通知重绘；事件异常不提交暂存状态。每次事件最多暂存一条非空、≤8192字符的发送意图，回调和同步重绘成功后才交给宿主；重复发送意图或后续表达式报错时不发送。请求一旦交给宿主，其网络执行不在本地状态事务的回滚范围内。

支持的表达式：

| 类别 | 语法/白名单 |
| --- | --- |
| 数据 | 引号字符串、有限数字、true/false/null、数组、普通对象（可简写字段）、自有成员/索引读取、length |
| 运算 | 括号；一元 `! + -`；`+ - * / %`；`== != === !== < > <= >=`；短路 `&& ||`；三元 |
| 回调 | 箭头表达式；箭头块内 const、表达式语句、return；不支持循环、赋值或递归 |
| 转换 | `Number()` / `String()`，只接收原始值，不执行自定义转换 |
| 数学 | `Math.min/max/round/floor/ceil/abs` |
| 数组 | `map/filter/slice/join`（map/filter 回调为内部箭头函数） |
| 字符串 | `trim/toLowerCase/toUpperCase/slice/includes` |

不支持模板字符串、spread、计算对象键、函数声明、任意 JavaScript 或 JSX；`map` 可生成数据/文本数组，不能生成标签节点。插值只输出字符串/数字/文本数组，null/布尔不显示，普通对象和函数不能直接渲染。数据必须无环、无 getter、无稀疏数组、无特殊原型；危险原型键拒绝访问。

## 4. 组件交集

标签区分大小写，属性用带引号的字面字符串或 `{表达式}`，例如 `padding={4}`。裸布尔属性等于 true，不能以 `disabled="false"` 代替布尔 false。没有任意 class/style/id/URL/事件扩展。

| 组件 | 属性与限制 |
| --- | --- |
| box | border 布尔；radius：none/sm/md/lg/xl/2xl（默认 md）；padding/gap：0–8 整数（默认4/3） |
| title | size：sm/md/lg/xl（默认 md） |
| caption、text | 无属性（不使用 size） |
| grid | columns：1–4 整数（默认2）；gap：0–8 整数（默认3） |
| grid-item | 无属性 |
| input、textarea | value、onChange、placeholder、disabled；不接受子内容 |
| slider | min/max/step/value/onChange/disabled；max>min、step>0；不接受子内容 |
| button | onClick、disabled |
| select | value、onChange、disabled；子项仅 option |
| option | value；仅放在 select 内；仅文本子内容 |
| checkbox | checked、onChange、disabled；标签内容为文本 |
| Chart | 仅 content；不接受子内容；见下方图表结构 |

`title/caption/text/button/checkbox` 内只放纯文本或 `text/caption`，不能嵌套交互控件或块级组件。布局容器中的源码文本可按 Markdown 渲染；表达式插值始终作为纯文本节点，不重新解析为 Markdown/HTML。文本组件/按钮等的内容也按纯文本呈现，不注入 HTML。

### 事件值

| 事件源 | onChange 的第一个参数 |
| --- | --- |
| input、textarea、select | 字符串 |
| slider | 数字 |
| checkbox | 布尔 |

不是 DOM event，不使用 `e.target.value`。`button.onClick` 无参数。`onChange={setMsg}` 可以直接传 setter；事件 handler 必须为内部箭头函数或 setter，不能是任意宿主函数。

### 图表结构

```text
<Chart content={{
  chartType:'bar',
  xKey:'label',
  series:[{dataKey:'value',label:'金额'}],
  data:[{label:'当前',value:5000}]
}}/>
```

- chartType 仅 `bar` / `line`（默认 bar），xKey 默认 `label`。
- series 必填，1–6 项；每项仅 dataKey 与可选 label，label 默认 dataKey。
- data 必填、最多64行，允许空数组；每行必须含横轴字段与各序列数值字段，序列值为有限数字且在 ±10¹² 内。不能把数组直接当作 Chart content。
- xKey/dataKey 为长度1–64的安全字段名，不能使用原型危险键。图例/横轴标签限120字符。
- 图表由宿主生成可访问的 SVG 与图例，不引入外部图表库或远程资源。

## 5. 完整交互示例

滑块更新数值，派生数据更新柱状图；输入有效内容后，用户点击按钮才请求新回合。

```genui
<genui version="1" id="budget">
{@body
  const [x,setX] = DIL.useState(5000);
  const chartData = [{label:'当前',value:x}];
  const [msg,setMsg] = DIL.useState('');
}
<box border radius="lg" padding={4} gap={3}>
  <title size="md">预算试算</title>
  <slider min={0} max={10000} step={100} value={x} onChange={setX}/>
  <text>当前预算：{x}</text>
  <Chart content={{chartType:'bar',xKey:'label',series:[{dataKey:'value',label:'金额'}],data:chartData}}/>
  <input value={msg} onChange={setMsg} placeholder="输入要继续讨论的问题"/>
  <button disabled={!msg.trim()} onClick={()=>GenUI.issueNewTurn(msg)}>发送新回合</button>
</box>
</genui>
```

## 6. 安全边界和资源预算

解释器是手写有界解析器与白名单求值器，**不使用 eval / Function / 动态 JS 编译**。能力对象不暴露宿主函数；禁止 DOM、网络请求、浏览器存储、全局对象、构造器与原型访问，不支持任意 HTML/CSS/script。

`GenUI.issueNewTurn(字符串)` 只能由用户明确、可信的交互触发。浏览器可信事件校验与解释器事件阶段校验均需通过；挂载、初始化、派生计算或渲染不得自动发消息，程序合成事件不构成授权。发送仍走宿主既有输入/并发/长度等检查，**不绕过工具确认卡、权限策略或发送约束**；不是直接调用模型或后端任意接口的通道。

预算是多层同时约束，不是可用容量保证；执行步数还计入数据复制、字符串处理等，组合操作可能更早耗尽。生成内容应明显小于上限。

| 层级 | 当前限制 |
| --- | --- |
| DSL 源码 | ≤60000，按 JavaScript 字符串 length（UTF-16 code units）计，不是 UTF-8 字节 |
| 解析/解释 | AST 节点≤3000；解析/AST/数据深度≤64；每次 view/dispatch 执行预算20000步；调用深度≤32 |
| 数据 | 数组≤1000项；单字符串≤16000；单对象≤256字段；hook≤64；禁止环/能力对象混入普通数据 |
| 渲染 | 组件及文本节点≤1024；树深度≤32；累计文本≤65536；图表≤64行、6序列 |
| 正文分区保护 | 每条正文最多32块；边界头≤1024；扫描源码保护阈值65536（不代表 DSL 可超过60000）；嵌套扫描保护8层但有效协议禁止嵌套 |

此外，input/textarea/select 等标量属性文本限8192、placeholder限240；宿主发送桥接文本限8192（仍可能有上层更严格约束）。slider 的 min/max/value 在 ±10¹² 内，step 为正且≤10¹²。未知属性、错误类型、非法范围均降级，不静默扩大能力。

## 7. 降级、持久化与恢复

1. 边界错误、重复 id、不支持版本、解析/执行/渲染失败或预算耗尽，**只影响对应块**；错误区提供受限源码查看，不把失败源码重新当作可执行 Markdown/HTML。
2. 正常 Markdown 与其他有效块继续展示；错误块不自动重试、不自动发起新回合。
3. 服务端保存原始 assistant `content`，包括 GenUI 边界和 DSL 源码。数据库结构、存储格式、NDJSON 事件契约均不变；不保存解释后 DOM、状态、用户尚未发送的输入。
4. 刷新/切换会话后按已存正文重新解析挂载、恢复初始状态，不恢复旧滑块位置或未发送文本。历史正文重新挂载不自动发消息。源码不可用/模块缺失/不支持版本时局部降级。

## 8. 验证

在项目根目录执行：

```sh
python -m py_compile prompt/genui_guide.py prompt/base_prompt.py
python -m pytest -q tests/test_prompt_slimming.py
node --test tests/test_workbench_ui.cjs
# 早期专用的 server/test_genui.py、server/tests/genui-*.test.cjs 与
# genui_browser_smoke.py 已不在仓库中；语法/渲染契约现由上述前端离线回归覆盖。
```

Python 回归（`tests/test_prompt_slimming.py`）遍历全部默认注册场景，验证角色不注入 GenUI 引导；另验证显式启用时只注入一次，且不影响工具 schema 或其他段。同一文件还覆盖工具索引、Skill 索引、会话 cwd 与可视化指引。折叠 / 浏览器 / 子代理指引与工具描述的分工契约分别在 `tests/test_workbench_tools_subagent.py` 与 `tools/test_browser_tools.py`。

测试使用 pytest `tmp_path` 隔离 Skill 根目录与临时文件（仓库无根 `conftest.py`，隔离由各测试文件自行构造）；不启动服务，不写生产数据库，不请求模型网络。
