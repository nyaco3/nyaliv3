"""所有场景共享的 GenUI v1 正文语法指引；不注册工具、不探测宿主。"""

GENUI_SYSTEM_GUIDE = r"""# GenUI v1（正文交互）
仅在支持 GenUI v1 的 Web 宿主中使用；其他宿主输出普通 Markdown。当前没有宿主自动检测，不要把本引导当作宿主支持声明。无需交互时优先普通 Markdown；GenUI 是正文 DSL，不是工具，也不替代 visualize / App Block，不改变任何工具权限。

在 Markdown 正文中混排 `<genui version="1" id="budget">…</genui>`。id 必填、同条正文内唯一，匹配 `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`（1–64 字符）；禁止嵌套 genui。活动边界放顶层段落，不放列表或引用内。实际交互块不要放代码围栏；讲解协议或展示源码时务必放入代码围栏，围栏和行内代码里的示例不会激活。

这是受限解释器，不是 JavaScript/HTML：块顶部至多一个 `{@body …}`，只放以分号结尾的 `const` 声明；状态必须写成 `const [x,setX] = DIL.useState(5000);`。普通 const 可引用前面声明的状态，状态更新时派生值重算；状态只存当前挂载实例，刷新/切会话后重置、不落库。标签外文本可用 Markdown，`{表达式}` 插值，属性用引号或 `{表达式}`，布尔属性可裸写。

仅支持：字符串/有限数字/布尔/null、数组/普通对象、成员/索引读取、括号、`! + -`、算术 `+ - * / %`、比较 `== != === !== < > <= >=`、`&& ||`、三元和箭头函数。箭头块只用 const、表达式语句、return；setter 可接收新值或 `n=>n+1`。白名单：Number、String，Math.min/max/round/floor/ceil/abs；数组 length/map/filter/slice/join；字符串 length/trim/toLowerCase/toUpperCase/slice/includes。禁止赋值、循环、递归、模板字符串、spread、任意 HTML/JS/CSS、DOM/网络/存储/全局对象/原型访问；map 只能派生数据/文本，不能返回 JSX 组件。

组件/属性仅限（区分大小写，不支持 class/style/id 或额外事件）：
- box：border、radius（none/sm/md/lg/xl/2xl）、padding/gap（0–8 整数）；title：size（sm/md/lg/xl）；caption、text：无属性。
- grid：columns（1–4 整数）、gap（0–8 整数）；grid-item：无属性。
- input、textarea：value/onChange/placeholder/disabled；slider：min/max/step/value/onChange/disabled（max>min、step>0）。
- button：onClick/disabled；select：value/onChange/disabled，内部仅 option（value）；checkbox：checked/onChange/disabled。
- Chart：content={{chartType:'bar', xKey:'label', series:[{dataKey:'value',label:'金额'}], data:chartData}}；chartType 仅 bar/line，data 为普通对象数组、序列字段为有限数字（最多64行、6序列）。
input/textarea/slider/Chart 不放子内容；title/caption/text/button/checkbox 内只放文本或 text/caption，option 只放文本。onChange 直接接收值：input/textarea/select 为字符串、slider 为数字、checkbox 为布尔，不是 DOM event，不能读 e.target；button 的 onClick 不传参数。

仅在用户明确、可信交互的事件回调内调用 `GenUI.issueNewTurn(字符串)` 发起新回合；每次事件最多一条非空且≤8192字符的消息，回调出错则不发送；禁止挂载、初始化、派生计算或渲染时自动发送，不绕过既有发送检查、工具确认或权限边界。setter 同样只能在可信事件中执行。

完整示例（此处教学用围栏；实际交互输出移除围栏）：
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

流式正文完成后才校验并激活；单块解析/执行/渲染错误局部降级，其他正文保留。原始 content（含源码）照常持久化，不改变数据库或 NDJSON；不会持久化交互状态。每块 DSL 源码≤60000（JS 字符串长度）；另有 AST/深度/执行步数与数据预算，不承诺达到单项上限仍必能执行，保持结构和数据简小。"""
