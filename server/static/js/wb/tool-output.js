/* NyaWorkbench.toolOutput —— grep 的纯展示投影；原始结果和业务正文不改写。
   与 tool_result_text.py 的 _grep_source / 成功 grep 分支保持一致。 */
(function (global) {
  "use strict";
  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});
  const RESULT_TRUNCATED = "[结果已截断：达到预算或搜索上限，请缩小范围或调整参数。]";
  const LINE_TRUNCATED = "[部分长行已截断：需要完整原文时请用 read_file 定位读取。]";

  function grepSource(matches) {
    const files = new Map();
    for (const item of matches) {
      if (!item || typeof item !== "object" || Array.isArray(item)
          || Object.keys(item).length !== 2
          || typeof item.path !== "string" || typeof item.content !== "string") return null;
      if (!files.has(item.path)) files.set(item.path, { lines: new Map(), raw: [] });
      const entry = files.get(item.path);
      let rows = [];
      for (const row of item.content.split("\n")) {
        if (row === "...") continue;
        const parsed = /^(\d+)([: -])([\s\S]*)$/.exec(row);
        if (!parsed) {
          // 旧窗口最后的换行不是额外源码行；其他未编号内容保留原文。
          if (!row && item.content.endsWith("\n")) continue;
          entry.raw.push(item.content);
          rows = [];
          break;
        }
        rows.push([BigInt(parsed[1]), parsed[2], parsed[3]]);
      }
      for (const [number, delimiter, original] of rows) {
        if (!entry.lines.has(number) || delimiter === ":") entry.lines.set(number, original);
      }
    }
    const parts = [];
    for (const [path, entry] of files) {
      const lines = [path];
      let previous = null;
      const numbers = Array.from(entry.lines.keys()).sort((a, b) => a < b ? -1 : a > b ? 1 : 0);
      for (const number of numbers) {
        if (previous !== null && number > previous + 1n) lines.push("...");
        lines.push(String(number) + " " + entry.lines.get(number));
        previous = number;
      }
      parts.push(lines.concat(entry.raw).join("\n"));
    }
    return parts.join("\n");
  }

  const text = (value) => typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const indent = (value) => value.split("\n").map((line) => "  " + line).join("\n");
  function plain(value) {
    if (Array.isArray(value)) {
      if (!value.length) return "（空列表）";
      if (value.some((item) => item !== null && typeof item === "object")) {
        return value.map((item) => {
          const lines = plain(item).split("\n");
          return "- " + lines[0] + (lines.length > 1 ? "\n" + indent(lines.slice(1).join("\n")) : "");
        }).join("\n");
      }
      return value.map(plain).join("\n");
    }
    if (value !== null && typeof value === "object") {
      return Object.entries(value).map(([key, item]) => field(key, item)).join("\n") || "（空对象）";
    }
    return text(value);
  }
  function field(key, value) {
    if ((key === "msg" || key === "message") && typeof value === "string") return value;
    if (["body", "output", "content", "markdown", "preview", "preview_tail"].includes(key)) {
      return key + ":\n" + text(value);
    }
    if (value !== null && typeof value === "object") return key + ":\n" + indent(plain(value));
    return key + ": " + text(value);
  }

  // null 表示不适用：调用方继续原有 raw 展示。非 grep（包括 read_file）不解析。
  function sourceView(name, raw) {
    if (name !== "grep" || typeof raw !== "string") return null;
    let data;
    try { data = JSON.parse(raw); } catch (_) { return null; }
    if (!data || Array.isArray(data) || data.ok !== true || !Array.isArray(data.matches)) return null;
    const source = grepSource(data.matches);
    if (source === null) return null;
    const parts = [];
    if (source) parts.push(source);
    else if (!data.truncated) parts.push("无匹配。");
    if (data.truncated) parts.push(RESULT_TRUNCATED);
    if (data.line_truncated) parts.push(LINE_TRUNCATED);
    const handled = new Set(["ok", "matches", "count", "returned", "truncated", "line_truncated"]);
    for (const [key, value] of Object.entries(data)) {
      if (handled.has(key)) continue;
      if (key === "count_is_lower_bound" && value === false) continue;
      parts.push(field(key, value));
    }
    return parts.join("\n") || "完成";
  }

  ns.toolOutput = Object.freeze({ sourceView });
})(window);
