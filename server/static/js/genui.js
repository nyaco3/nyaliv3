/* GenUI v1: bounded body partitioning and dependency-free, allowlisted DOM rendering.
 * Loading this file does not parse a program or execute any user-provided JavaScript.
 */
(function (global) {
  "use strict";
  const limits = Object.freeze({ blocks: 32, source: 65536, header: 1024, nesting: 8,
    nodes: 1024, depth: 32, text: 65536, chartRows: 64, chartSeries: 6 });
  const own = (value, key) => Object.prototype.hasOwnProperty.call(value, key);
  const plain = (value) => value !== null && typeof value === "object" &&
    (Object.getPrototypeOf(value) === Object.prototype || Object.getPrototypeOf(value) === null);
  const fail = (message) => { throw new Error("GenUI: " + message); };
  const isSpace = (c) => c !== undefined && /\s/.test(c);
  const opening = (text, at) => text.startsWith("<genui", at) &&
    (at + 6 === text.length || isSpace(text[at + 6]) || text[at + 6] === ">" || text[at + 6] === "/");

  function header(text, start) {
    let quote = "", end = start + 6;
    for (; end < text.length && end - start <= limits.header; end++) {
      const c = text[end];
      if (quote) { if (c === quote) quote = ""; }
      else if (c === "\"" || c === "'") quote = c;
      else if (c === ">") break;
    }
    if (end - start > limits.header) return { end: -1, error: "边界标签过长" };
    if (end === text.length) return { end: -1 };
    const attrs = Object.create(null);
    let i = start + 6, error = "";
    while (i < end) {
      if (!isSpace(text[i])) { error = "边界属性格式无效"; break; }
      while (i < end && isSpace(text[i])) i++;
      if (i === end) break;
      const begin = i;
      while (i < end && /[A-Za-z0-9_-]/.test(text[i])) i++;
      const name = text.slice(begin, i);
      while (isSpace(text[i])) i++;
      if (!name || text[i++] !== "=") { error = "边界属性格式无效"; break; }
      while (isSpace(text[i])) i++;
      const q = text[i++];
      if (q !== "\"" && q !== "'") { error = "边界属性必须使用引号"; break; }
      const valueStart = i;
      while (i < end && text[i] !== q) i++;
      if (i === end) { error = "边界属性未闭合"; break; }
      if (own(attrs, name) || (name !== "version" && name !== "id")) error = "边界含重复或未知属性";
      attrs[name] = text.slice(valueStart, i++);
    }
    if (!error && attrs.version !== "1") error = "仅支持 GenUI version=1";
    if (!error && (typeof attrs.id !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$/.test(attrs.id))) error = "GenUI id 缺失或无效";
    return { end: end + 1, id: attrs.id || "", version: attrs.version || "", error };
  }

  // Scan, do not regex-split: strings/comments in body or expressions cannot close a block.
  function blockEnd(text, start) {
    let braces = 0, quote = "", comment = "", tag = false, depth = 1, error = "";
    for (let i = start; i < text.length; i++) {
      if (i - start > limits.source) return { end: text.length, sourceEnd: start + limits.source,
        complete: false, error: "组件源码超过长度限制；剩余正文已安全折叠" };
      const c = text[i], next = text[i + 1];
      if (comment === "line") { if (c === "\n") comment = ""; continue; }
      if (comment === "block") { if (c === "*" && next === "/") { comment = ""; i++; } continue; }
      if (quote) { if (c === "\\") i++; else if (c === quote) quote = ""; continue; }
      if ((braces || tag) && (c === "\"" || c === "'" || c === "`")) { quote = c; continue; }
      if (braces && c === "/" && (next === "/" || next === "*")) {
        comment = next === "/" ? "line" : "block"; i++; continue;
      }
      if (c === "{") { braces++; continue; }
      if (braces) { if (c === "}") braces--; continue; }
      if (text.startsWith("</genui", i)) {
        let j = i + 7;
        while (isSpace(text[j])) j++;
        if (text[j] === ">") {
          depth--;
          if (!depth) return { end: j + 1, sourceEnd: i, complete: true, error };
          i = j; tag = false; continue;
        }
      }
      if (opening(text, i)) {
        const nested = header(text, i);
        error = "不允许嵌套 GenUI 边界";
        depth++;
        if (depth > limits.nesting) return { end: text.length, sourceEnd: Math.min(text.length, start + limits.source),
          complete: false, error: "嵌套边界超过限制；剩余正文已安全折叠" };
        if (nested.end < 0) return { end: text.length, sourceEnd: Math.min(text.length, start + limits.source), complete: false, error };
        i = nested.end - 1; tag = false; continue;
      }
      if (c === "<" && /[A-Za-z/]/.test(next || "")) tag = true;
      else if (c === ">") tag = false;
    }
    return { end: text.length, sourceEnd: Math.min(text.length, start + limits.source), complete: false,
      error: text.length - start > limits.source ? "组件源码超过长度限制；剩余正文已安全折叠" : error };
  }

  function split(input, { final = false } = {}) {
    const text = String(input == null ? "" : input), segments = [], seen = new Set();
    let i = 0, markdownStart = 0, lineEnd = -1, fence = null, count = 0, quoteContinuation = false;
    let listContext = false, listBlank = false;
    // Index delimiter runs once: unmatched delimiters must not cause quadratic rescans.
    let ticks;
    function inlineEnd(start, width) {
      if (!ticks) {
        ticks = new Map();
        let at = 0;
        while ((at = text.indexOf("`", at)) >= 0) {
          let end = at + 1;
          while (text[end] === "`") end++;
          const length = end - at;
          if (!ticks.has(length)) ticks.set(length, []);
          ticks.get(length).push({ start: at, end }); at = end;
        }
      }
      const runs = ticks.get(width) || [];
      let low = 0, high = runs.length;
      while (low < high) { const mid = (low + high) >>> 1; if (runs[mid].start < start) low = mid + 1; else high = mid; }
      return low < runs.length ? runs[low].end : -1;
    }
    const markdown = (end) => {
      if (end > markdownStart) segments.push({ type: "markdown", text: text.slice(markdownStart, end) });
    };
    while (i < text.length) {
      if (i > lineEnd) {
        const lineStart = i === 0 || text[i - 1] === "\n" ? i : text.lastIndexOf("\n", i - 1) + 1;
        lineEnd = text.indexOf("\n", i);
        if (lineEnd < 0) lineEnd = text.length;
        const line = text.slice(lineStart, lineEnd).replace(/\r$/, "");
        if (fence) {
          const close = /^([ \t]*)(`+|~+)[ \t]*$/.exec(line);
          const indent = close ? close[1].replace(/\t/g, "    ").length : 0;
          if (close && indent <= fence.indent + 3 && close[2][0] === fence.char && close[2].length >= fence.length) fence = null;
          i = lineEnd + 1; continue;
        }
        if (/^ {0,3}>/.test(line)) { quoteContinuation = true; i = lineEnd + 1; continue; }
        // Conservative Markdown containers: UI is only active in top-level prose.
        // Never reinterpret list code or lazy continuations as executable components.
        if (/^[ \t]*(?:[-+*]|\d{1,9}[.)])[ \t]+/.test(line)) {
          listContext = true; listBlank = false; i = lineEnd + 1; continue;
        }
        if (listContext) {
          if (!line.trim()) { listBlank = true; i = lineEnd + 1; continue; }
          if (!listBlank || /^[ \t]/.test(line)) { i = lineEnd + 1; continue; }
          listContext = false;
        }
        if (!line.trim()) quoteContinuation = false;
        if (quoteContinuation || /^(?: {4}|\t)/.test(line)) { i = lineEnd + 1; continue; }
        // A fence may start on the same line as a (possibly nested) list marker.
        let content = line, containerIndent = 0;
        for (let nesting = 0; nesting < limits.nesting; nesting++) {
          const marker = /^ {0,3}(?:[-+*]|\d{1,9}[.)])[ \t]+/.exec(content);
          if (!marker) break;
          content = content.slice(marker[0].length); containerIndent += marker[0].replace(/\t/g, "    ").length;
        }
        const open = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(content);
        if (open && !(open[1][0] === "`" && open[2].includes("`"))) {
          fence = { char: open[1][0], length: open[1].length, indent: containerIndent }; i = lineEnd + 1; continue;
        }
      }
      if (text[i] === "\\" && i + 1 < text.length) { i += 2; continue; }
      if (text[i] === "`") {
        let end = i + 1;
        while (text[end] === "`") end++;
        const close = inlineEnd(end, end - i);
        if (close >= 0) { i = close; continue; }
        i = end; continue;
      }
      const tail = text.slice(i, Math.min(text.length, i + 6));
      const partial = text[i] === "<" && text.length - i >= 2 && text.length - i < 6 && "<genui".startsWith(tail);
      if (!partial && !opening(text, i)) { i++; continue; }
      markdown(i);
      count++;
      if (count > limits.blocks) {
        segments.push({ type: "genui", id: "", version: "", source: text.slice(i, i + limits.source), raw: text.slice(i),
          complete: false, error: "GenUI 块数超过限制；剩余正文已安全折叠" });
        markdownStart = text.length; break;
      }
      const h = partial ? { end: -1 } : header(text, i);
      if (h.end < 0) {
        segments.push({ type: "genui", id: h.id || "", version: h.version || "", source: "", raw: text.slice(i),
          complete: false, ...(h.error || final ? { error: h.error || "GenUI 边界未完整接收" } : {}) });
        markdownStart = text.length; break;
      }
      const b = blockEnd(text, h.end);
      let error = h.error || b.error || (!b.complete && final ? "GenUI 结束边界缺失" : "");
      if (h.id && seen.has(h.id)) error = "同一正文内 GenUI id 重复";
      if (h.id) seen.add(h.id);
      segments.push({ type: "genui", id: h.id, version: h.version, source: text.slice(h.end, b.sourceEnd),
        raw: text.slice(i, b.end), complete: b.complete, ...(error ? { error } : {}) });
      i = b.end; markdownStart = i;
      // A block can end mid-line; recalculate Markdown context at the new position.
      lineEnd = i - 1;
    }
    markdown(text.length);
    return segments;
  }

  const schemas = Object.freeze({
    box: ["border", "radius", "padding", "gap"], title: ["size"], caption: [], text: [],
    grid: ["columns", "gap"], "grid-item": [],
    input: ["value", "onChange", "placeholder", "disabled"], textarea: ["value", "onChange", "placeholder", "disabled"],
    slider: ["min", "max", "step", "value", "onChange", "disabled"], button: ["disabled", "onClick"],
    select: ["value", "onChange", "disabled"], option: ["value"], checkbox: ["checked", "onChange", "disabled"], Chart: ["content"]
  });
  const scalar = (v, fallback = "", max = 8192) => {
    if (v === undefined || v === null) return fallback;
    if (!["string", "number", "boolean"].includes(typeof v) || (typeof v === "number" && !Number.isFinite(v))) fail("属性必须为有限文本值");
    const result = String(v);
    if (result.length > max) fail("属性文本过长");
    return result;
  };
  const number = (v, fallback, min, max, integer = false) => {
    if (v === undefined) return fallback;
    if (typeof v !== "number" || !Number.isFinite(v) || v < min || v > max || (integer && !Number.isInteger(v))) fail("数值属性超出范围");
    return v;
  };
  const bool = (v) => { if (v !== undefined && typeof v !== "boolean") fail("布尔属性无效"); return v === true; };
  const choice = (v, fallback, values) => { if (v === undefined) return fallback; if (!values.includes(v)) fail("枚举属性无效"); return v; };
  const safeKey = (v) => typeof v === "string" && v.length > 0 && v.length <= 64 && !["__proto__", "prototype", "constructor"].includes(v);

  function chartContent(content) {
    if (!plain(content)) fail("Chart content 必须是普通对象");
    if (Object.keys(content).some((key) => !["chartType", "xKey", "series", "data"].includes(key))) fail("Chart 含未知字段");
    const chartType = choice(content.chartType, "bar", ["bar", "line"]), xKey = content.xKey === undefined ? "label" : content.xKey;
    if (!safeKey(xKey)) fail("Chart xKey 无效");
    if (!Array.isArray(content.series) || !content.series.length || content.series.length > limits.chartSeries) fail("Chart series 数量无效");
    if (!Array.isArray(content.data) || content.data.length > limits.chartRows) fail("Chart data 数量无效");
    for (const array of [content.series, content.data]) {
      for (let index = 0; index < array.length; index++) if (!own(array, index)) fail("Chart 不接受稀疏数组");
    }
    const series = content.series.map((s) => {
      if (!plain(s) || !safeKey(s.dataKey) || Object.keys(s).some((key) => !["dataKey", "label"].includes(key))) fail("Chart series 无效");
      return { dataKey: s.dataKey, label: scalar(s.label, s.dataKey, 120) };
    });
    const data = content.data.map((row) => {
      if (!plain(row) || !own(row, xKey)) fail("Chart 行或横轴字段无效");
      return { label: scalar(row[xKey], "", 120), values: series.map((s) => {
        if (!own(row, s.dataKey) || typeof row[s.dataKey] !== "number") fail("Chart 缺少有限数值字段");
        return number(row[s.dataKey], 0, -1e12, 1e12);
      }) };
    });
    return { chartType, series, data };
  }

  // Turn interpreter nodes into an entirely validated plan before touching live controls.
  function planView(view) {
    let count = 0, textLength = 0;
    function walk(nodes, depth, mode = "markdown", parent = "") {
      if (!Array.isArray(nodes) || depth > limits.depth) fail("组件树深度或子节点无效");
      const out = [];
      for (const node of nodes) {
        if (++count > limits.nodes || !plain(node)) fail("组件节点数量或类型无效");
        if (node.type === "text") {
          if (typeof node.value !== "string") fail("文本节点无效");
          textLength += node.value.length;
          if (textLength > limits.text) fail("组件文本过长");
          const textMode = node.literal === true ? "plain" : mode;
          const previous = out[out.length - 1];
          if (previous && previous.tag === "$" + textMode) previous.value += node.value;
          else out.push({ tag: "$" + textMode, value: node.value });
          continue;
        }
        if (node.type !== "element" || typeof node.tag !== "string" || !own(schemas, node.tag)) fail("未注册的组件");
        const tag = node.tag, p = node.props === undefined ? {} : node.props;
        if (!plain(p) || Object.keys(p).some((key) => !schemas[tag].includes(key))) fail("组件含未允许的属性");
        const props = {};
        if (["input", "textarea", "slider", "button", "select", "checkbox"].includes(tag)) props.disabled = bool(p.disabled);
        if (own(p, "onChange")) props.onChange = p.onChange;
        if (own(p, "onClick")) props.onClick = p.onClick;
        if (tag === "box") {
          props.border = bool(p.border); props.radius = choice(p.radius, "md", ["none", "sm", "md", "lg", "xl", "2xl"]);
          props.padding = number(p.padding, 3, 0, 8, true); props.gap = number(p.gap, 2, 0, 8, true);
        }
        if (tag === "title") props.size = choice(p.size, "md", ["sm", "md", "lg", "xl"]);
        if (tag === "grid") { props.columns = number(p.columns, 2, 1, 4, true); props.gap = number(p.gap, 2, 0, 8, true); }
        if (["input", "textarea", "select", "option"].includes(tag)) props.value = scalar(p.value);
        if (["input", "textarea"].includes(tag)) props.placeholder = scalar(p.placeholder, "", 240);
        if (tag === "slider") {
          props.min = number(p.min, 0, -1e12, 1e12); props.max = number(p.max, 100, -1e12, 1e12);
          props.step = number(p.step, 1, Number.MIN_VALUE, 1e12);
          if (props.max <= props.min) fail("slider max 必须大于 min");
          props.value = Math.min(props.max, Math.max(props.min, number(p.value, props.min, -1e12, 1e12)));
        }
        if (tag === "checkbox") props.checked = bool(p.checked);
        if (tag === "Chart") props.chart = chartContent(p.content);
        if (tag === "option" && parent !== "select") fail("option 只能置于 select 内");
        const childMode = ["title", "caption", "text", "button", "option", "checkbox"].includes(tag) ? "plain" : "markdown";
        const children = walk(node.children === undefined ? [] : node.children, depth + 1, childMode, tag);
        if (["input", "textarea", "slider", "Chart"].includes(tag) && children.some((c) => c.tag[0] !== "$" || c.value.trim())) fail("该组件不接受子内容");
        if (tag === "select" && children.some((c) => c.tag !== "option" && !(c.tag[0] === "$" && !c.value.trim()))) fail("select 只接受 option");
        if (tag === "option" && children.some((c) => c.tag !== "$plain")) fail("option 只接受文本");
        if (["title", "caption", "text", "button", "checkbox"].includes(tag) && children.some((c) => c.tag !== "$plain" && !["text", "caption"].includes(c.tag))) fail("文本或控件内不接受交互式/块级组件");
        out.push({ tag, props, children: ["input", "textarea", "slider", "Chart"].includes(tag) ? [] : children.filter((c) => tag !== "select" || c.tag === "option") });
      }
      if (mode !== "markdown") return out;
      // Formatting between layout components is not a visible child: an empty
      // wrapper still consumes a grid cell or a flex gap. Keep text-bearing
      // Markdown byte-for-byte, and keep explicit literal whitespace. Source
      // spaces between two text runs are semantic, not layout indentation.
      const layout = [];
      for (let index = 0; index < out.length; index++) {
        let item = out[index];
        if (item.tag === "$markdown" && /^[ \t\r\n]*$/.test(item.value)) {
          const before = out[index - 1], after = out[index + 1];
          if (!item.value || !before || !after || before.tag[0] !== "$" || after.tag[0] !== "$") continue;
          item = { tag: "$plain", value: item.value };
        }
        const previous = layout[layout.length - 1];
        if (item.tag === "$plain" && previous && previous.tag === "$plain") previous.value += item.value;
        else layout.push(item);
      }
      return layout;
    }
    return walk(view, 0);
  }

  let chartId = 0;
  function renderChart(doc, target, content) {
    target.replaceChildren();
    const { chartType, series, data } = content;
    if (!data.length) { const empty = doc.createElement("p"); empty.className = "genui-chart-empty"; empty.textContent = "暂无图表数据"; target.appendChild(empty); return; }
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = (tag, attrs, text, parent) => {
      const el = doc.createElementNS(svgNS, tag);
      for (const [key, value] of Object.entries(attrs || {})) el.setAttribute(key, String(value));
      if (text !== undefined) el.textContent = text;
      if (parent) parent.appendChild(el);
      return el;
    };
    const id = "genui-chart-" + (++chartId), title = chartType === "bar" ? "柱状图" : "折线图";
    const root = svg("svg", { viewBox: "0 0 640 300", role: "img", "aria-labelledby": id + "-title " + id + "-desc", class: "genui-chart-svg" });
    svg("title", { id: id + "-title" }, title + " · " + data.length + " 项", root);
    svg("desc", { id: id + "-desc" }, data.map((row) => row.label + ": " + series.map((s, i) => s.label + " " + row.values[i]).join("，")).join("；"), root);
    let low = 0, high = 0;
    for (const row of data) for (const value of row.values) { low = Math.min(low, value); high = Math.max(high, value); }
    if (low === high) { low = -1; high = 1; }
    const left = 68, right = 624, top = 20, bottom = 248, width = right - left;
    const y = (v) => bottom - (v - low) / (high - low) * (bottom - top);
    const format = (v) => Math.abs(v) >= 1e6 || (v !== 0 && Math.abs(v) < 0.001) ? v.toExponential(1) : String(Number(v.toPrecision(4)));
    for (let tick = 0; tick <= 4; tick++) {
      const value = low + (high - low) * tick / 4, pos = y(value);
      svg("line", { x1: left, x2: right, y1: pos, y2: pos, class: "genui-chart-grid" }, undefined, root);
      svg("text", { x: left - 8, y: pos + 4, "text-anchor": "end", class: "genui-chart-label" }, format(value), root);
    }
    svg("line", { x1: left, x2: right, y1: y(0), y2: y(0), class: "genui-chart-zero" }, undefined, root);
    const step = width / data.length;
    for (let s = 0; s < series.length; s++) {
      if (chartType === "bar") {
        const barWidth = step * 0.76 / series.length;
        data.forEach((row, n) => {
          const value = row.values[s], topY = Math.min(y(value), y(0));
          const bar = svg("rect", { x: left + step * n + step * 0.12 + s * barWidth,
            y: topY, width: Math.max(0.2, barWidth - 1), height: Math.abs(y(value) - y(0)), class: "genui-series-" + s }, undefined, root);
          svg("title", {}, row.label + " · " + series[s].label + ": " + value, bar);
        });
      } else {
        const points = data.map((row, n) => (left + step * (n + 0.5)) + "," + y(row.values[s])).join(" ");
        svg("polyline", { points, class: "genui-chart-line genui-series-" + s }, undefined, root);
        data.forEach((row, n) => {
          const dot = svg("circle", { cx: left + step * (n + 0.5), cy: y(row.values[s]), r: 3, class: "genui-series-" + s }, undefined, root);
          svg("title", {}, row.label + " · " + series[s].label + ": " + row.values[s], dot);
        });
      }
    }
    const every = Math.max(1, Math.ceil(data.length / 7));
    data.forEach((row, n) => {
      if (n % every === 0 || n === data.length - 1) svg("text", { x: left + step * (n + 0.5), y: bottom + 25,
        "text-anchor": n === 0 ? "start" : n === data.length - 1 ? "end" : "middle", class: "genui-chart-label" },
        row.label.length > 10 ? row.label.slice(0, 9) + "…" : row.label, root);
    });
    target.appendChild(root);
    const legend = doc.createElement("ul"); legend.className = "genui-chart-legend"; legend.setAttribute("aria-label", "图例");
    series.forEach((s, i) => {
      const item = doc.createElement("li"), dot = doc.createElement("span");
      dot.className = "genui-legend-dot genui-series-" + i; dot.setAttribute("aria-hidden", "true");
      item.appendChild(dot); item.appendChild(doc.createTextNode(s.label)); legend.appendChild(item);
    });
    target.appendChild(legend);
  }

  function mount(container, source, options = {}) {
    const doc = container && container.ownerDocument;
    if (!doc || typeof container.appendChild !== "function") fail("mount 需要 DOM 容器");
    const surface = doc.createElement("section"); surface.className = "genui-surface";
    surface.setAttribute("aria-label", "交互内容"); container.appendChild(surface);
    let runtime = null, destroyed = false, failed = false, painting = false, dirty = false, trustedDispatch = false;
    let pendingTurn = null;
    let records = [];
    const code = typeof source === "string" ? source : "";
    const notifyLayout = () => { if (!destroyed && typeof options.onLayout === "function") { try { options.onLayout(); } catch (_) { /* Host scrolling is not part of the DSL. */ } } };
    const retire = (rec) => { rec.alive = false; for (const child of rec.children || []) retire(child); };
    function showError(error) {
      if (destroyed || failed) return;
      failed = true; records.forEach(retire); records = [];
      surface.replaceChildren(); surface.className = "genui-surface genui-error";
      const message = doc.createElement("p"); message.setAttribute("role", "alert");
      message.textContent = "此交互块无法显示：" + String(error && error.message || "组件错误").slice(0, 180);
      const details = doc.createElement("details"), summary = doc.createElement("summary"), pre = doc.createElement("pre");
      summary.textContent = "查看组件源码"; pre.textContent = code.slice(0, limits.source) + (code.length > limits.source ? "\n…（已截断）" : "");
      details.appendChild(summary); details.appendChild(pre); surface.appendChild(message); surface.appendChild(details); notifyLayout();
    }
    function send(rec, event) {
      if (destroyed || failed || !rec.alive || rec.plan.props.disabled || rec.composing) return;
      const tag = rec.plan.tag, props = rec.plan.props, button = tag === "button";
      const handler = props[button ? "onClick" : "onChange"];
      if (handler === undefined || handler === null) { if (!button) update(); return; }
      const value = tag === "checkbox" ? rec.control.checked : tag === "slider" ? Number(rec.control.value) : rec.control.value;
      if (!button && rec.lastEmitted === value) return;
      if (!button) rec.lastEmitted = value;
      trustedDispatch = event.isTrusted === true;
      pendingTurn = null;
      try {
        runtime.dispatch(handler, button ? [] : [value], { trusted: trustedDispatch });
        // A controlled value must be reconciled even if a handler left state unchanged.
        if (!button) update();
        if (pendingTurn !== null && !failed && !destroyed) options.issueNewTurn(pendingTurn);
      }
      catch (error) { showError(error); }
      finally { trustedDispatch = false; pendingTurn = null; }
    }
    function createRecord(plan) {
      const tags = { box: "div", title: "h3", caption: "p", text: "span", grid: "div", "grid-item": "div", slider: "div", checkbox: "label", Chart: "figure" };
      const rec = { plan, alive: true, children: [], el: doc.createElement(plan.tag[0] === "$" ? (plan.tag === "$plain" ? "span" : "div") : tags[plan.tag] || plan.tag) };
      rec.holder = rec.el;
      if (plan.tag[0] === "$") { rec.el.className = plan.tag === "$plain" ? "genui-plain" : "genui-markdown"; return rec; }
      rec.el.className = "genui-" + plan.tag.toLowerCase();
      if (plan.tag === "slider" || plan.tag === "checkbox") {
        rec.control = doc.createElement("input"); rec.control.type = plan.tag === "slider" ? "range" : "checkbox";
        rec.el.appendChild(rec.control);
        const child = doc.createElement(plan.tag === "slider" ? "output" : "span"); rec.el.appendChild(child);
        if (plan.tag === "slider") { rec.output = child; child.setAttribute("aria-hidden", "true"); }
        else rec.holder = child;
      } else if (["input", "textarea", "button", "select"].includes(plan.tag)) rec.control = rec.el;
      if (plan.tag === "input") rec.control.type = "text";
      if (plan.tag === "button") rec.control.type = "button";
      if (rec.control) {
        const eventType = plan.tag === "button" ? "click" : ["select", "checkbox"].includes(plan.tag) ? "change" : "input";
        rec.control.addEventListener(eventType, (event) => send(rec, event));
        if (["input", "textarea"].includes(plan.tag)) {
          rec.control.addEventListener("compositionstart", () => { rec.composing = true; });
          rec.control.addEventListener("compositionend", (event) => { rec.composing = false; send(rec, event); });
        }
      }
      return rec;
    }
    function patch(rec, plan) {
      const previous = rec.plan; rec.plan = plan;
      if (plan.tag[0] === "$") {
        if (rec.renderedValue !== plan.value) {
          rec.el.replaceChildren();
          if (plan.tag === "$markdown" && typeof options.renderMarkdown === "function") options.renderMarkdown(rec.el, plan.value);
          else rec.el.appendChild(doc.createTextNode(plan.value));
          rec.renderedValue = plan.value;
        }
        return;
      }
      const p = plan.props, tag = plan.tag, field = rec.control;
      if (tag === "box") {
        rec.el.className = "genui-box genui-radius-" + p.radius + (p.border ? " genui-bordered" : "");
        rec.el.style.setProperty("--genui-padding", p.padding * 0.25 + "rem"); rec.el.style.setProperty("--genui-gap", p.gap * 0.25 + "rem");
      }
      if (tag === "grid") {
        rec.el.style.setProperty("--genui-columns", String(p.columns)); rec.el.style.setProperty("--genui-gap", p.gap * 0.25 + "rem");
      }
      if (tag === "title") rec.el.className = "genui-title genui-title-" + p.size;
      if (field) {
        field.disabled = p.disabled;
        if (tag === "input" || tag === "textarea") {
          field.placeholder = p.placeholder; field.setAttribute("aria-label", p.placeholder || (tag === "textarea" ? "多行输入" : "输入内容"));
        }
        if (tag === "slider") {
          field.min = String(p.min); field.max = String(p.max); field.step = String(p.step);
          field.setAttribute("aria-label", "数值，范围 " + p.min + " 至 " + p.max); rec.output.textContent = String(p.value);
        }
        if (tag === "select") field.setAttribute("aria-label", "选择一项");
        if (tag === "checkbox") {
          field.checked = p.checked;
          if (!plan.children.some((c) => c.tag !== "$plain" || c.value.trim())) field.setAttribute("aria-label", "选项");
          else field.removeAttribute("aria-label");
        }
      }
      if (tag === "option") rec.el.value = p.value;
      if (tag === "Chart") {
        const signature = JSON.stringify(p.chart);
        if (rec.chartSignature !== signature) { renderChart(doc, rec.el, p.chart); rec.chartSignature = signature; }
      } else if (tag === "option") {
        const label = plan.children.map((child) => child.value).join("");
        if (rec.el.textContent !== label) rec.el.textContent = label;
      } else if (tag !== "slider") rec.children = reconcile(rec.holder, rec.children, plan.children);
      // Do not detach a stable field or assign its value unnecessarily (caret/selection/drag).
      if (field && own(p, "value") && !rec.composing && String(field.value) !== String(p.value)) {
        const focused = doc.activeElement === field, start = field.selectionStart, end = field.selectionEnd, direction = field.selectionDirection;
        field.value = String(p.value);
        if (focused && typeof field.setSelectionRange === "function" && typeof start === "number") {
          try { field.setSelectionRange(Math.min(start, field.value.length), Math.min(end, field.value.length), direction || "none"); } catch (_) { /* range/select have no selection */ }
        }
      }
      if (previous !== plan && !rec.composing && field && tag !== "button") rec.lastEmitted = tag === "checkbox" ? field.checked : tag === "slider" ? Number(field.value) : field.value;
    }
    function reconcile(parent, old, plans) {
      const next = [];
      plans.forEach((plan, index) => {
        let rec = old[index];
        if (!rec || rec.plan.tag !== plan.tag) {
          if (rec) { retire(rec); if (rec.el.parentNode === parent) parent.removeChild(rec.el); }
          rec = createRecord(plan);
        }
        patch(rec, plan); next.push(rec);
        if (parent.childNodes[index] !== rec.el) parent.insertBefore(rec.el, parent.childNodes[index] || null);
      });
      old.slice(plans.length).forEach((rec) => { retire(rec); if (rec.el.parentNode === parent) parent.removeChild(rec.el); });
      return next;
    }
    function update() {
      if (destroyed || failed) return;
      if (!runtime || painting) { dirty = true; return; }
      painting = true;
      try {
        let passes = 0;
        do {
          dirty = false;
          if (++passes > 8) fail("重复渲染超过限制");
          records = reconcile(surface, records, planView(runtime.view()));
        } while (dirty && !failed && !destroyed);
        notifyLayout();
      } catch (error) { showError(error); }
      finally { painting = false; }
    }
    try {
      if (typeof source !== "string" || source.length > limits.source) fail("组件源码类型或长度无效");
      const language = global.NyaGenUILanguage;
      if (!language || typeof language.create !== "function") fail("语言模块尚未加载");
      runtime = language.create(source, { onUpdate: update, issueNewTurn(text) {
        if (destroyed || failed || !trustedDispatch || typeof options.issueNewTurn !== "function") return;
        const message = scalar(text, "", 8192);
        if (!message.trim() || pendingTurn !== null) fail("每次事件只能提交一条非空消息");
        pendingTurn = message;
      } });
      if (!runtime || typeof runtime.view !== "function" || typeof runtime.dispatch !== "function") fail("语言模块接口无效");
      update();
    } catch (error) { showError(error); }
    return { get runtime() { return runtime; }, destroy() {
      if (destroyed) return;
      destroyed = true; records.forEach(retire); records = [];
      if (surface.parentNode) surface.parentNode.removeChild(surface);
    } };
  }
  // Chat body orchestration. Streaming never mounts DSL, even when a closing
  // tag has arrived: later Markdown delimiters may still change its context.
  const bodyStates = new WeakMap(), activeBodies = new Set();
  function clearBody(record) {
    record.instances.forEach((instance) => instance.destroy());
    record.instances = []; record.hosts = [];
  }
  function diagnostic(doc, parent, message, raw, pending) {
    const surface = doc.createElement("section");
    surface.className = "genui-surface " + (pending ? "genui-pending" : "genui-error");
    const label = doc.createElement("p"); label.textContent = message;
    label.setAttribute("role", pending ? "status" : "alert"); surface.appendChild(label);
    if (!pending) {
      const details = doc.createElement("details"), summary = doc.createElement("summary"), pre = doc.createElement("pre");
      summary.textContent = "查看组件源码"; pre.textContent = raw.slice(0, limits.source);
      details.appendChild(summary); details.appendChild(pre); surface.appendChild(details);
    }
    parent.appendChild(surface);
  }
  function renderBody(container, text, options = {}) {
    let record = bodyStates.get(container);
    const final = options.final === true;
    if (!record) {
      record = { container, text: null, final: false, instances: [], hosts: [] };
      bodyStates.set(container, record); activeBodies.add(record);
    }
    if (record.text === text && record.final === final) return;
    clearBody(record); container.replaceChildren(); record.text = text; record.final = final;
    const doc = container.ownerDocument;
    for (const part of split(text, { final })) {
      if (part.type === "markdown") {
        const prose = doc.createElement("div"); prose.className = "genui-prose";
        if (typeof options.renderMarkdown === "function") options.renderMarkdown(prose, part.text);
        else prose.textContent = part.text;
        container.appendChild(prose);
      } else if (!final) {
        diagnostic(doc, container, "交互内容生成中…", "", true);
      } else if (part.error || !part.complete) {
        diagnostic(doc, container, "此交互块无法显示：" + (part.error || "源码未完整接收"), part.raw, false);
      } else {
        const host = doc.createElement("fieldset"); host.className = "genui-host";
        host.disabled = options.busy === true; container.appendChild(host); record.hosts.push(host);
        record.instances.push(mount(host, part.source, {
          renderMarkdown: options.renderMarkdown, issueNewTurn: options.issueNewTurn, onLayout: options.onLayout
        }));
      }
    }
  }
  function setBusy(busy) {
    activeBodies.forEach((record) => record.hosts.forEach((host) => { host.disabled = busy === true; }));
  }
  function reset() {
    activeBodies.forEach((record) => { clearBody(record); bodyStates.delete(record.container); });
    activeBodies.clear();
  }
  const api = Object.freeze({ split, mount, limits, renderBody, setBusy, reset });
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  global.NyaGenUI = api;
})(typeof globalThis !== "undefined" ? globalThis : window);
