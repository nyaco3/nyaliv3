/* ============================================================
   NyaWorkbench.rail —— 右栏单卡的五个标签：工具 / 上下文 / 待办 / 计划 / 后台
   - 标签按 WAI-ARIA tabs：roving tabindex，←/→/Home/End 切换；
   - 工具：说明默认收起两行，可有限展开；开关调用会话级策略 PUT；
   - 上下文：模型视图 UTF-8 字节分类（不是 token），不展示任何隐藏推理原文；
   - 计划：只在进入标签 / 手动刷新 / 操作响应时读取；倒计时纯本地，到点显示「等待执行」；
   - 后台：会话内异步命令的只读快照，手动刷新。
   本模块只渲染 DOM 与做纯计算；所有请求由 app.js 发起。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  /* ---- 标签控制器 ---- */
  function createTabs(opts) {
    const tabs = opts.tabs;
    let current = null;

    function select(key, options = {}) {
      const target = tabs.find((t) => t.key === key) || tabs[0];
      if (!target) return;
      const changed = current !== target.key;
      current = target.key;
      tabs.forEach((t) => {
        const on = t === target;
        t.tab.setAttribute("aria-selected", String(on));
        t.tab.tabIndex = on ? 0 : -1;
        t.tab.classList.toggle("is-active", on);
        t.panel.hidden = !on;
      });
      if (options.focus) target.tab.focus();
      if (typeof opts.onSelect === "function") opts.onSelect(target.key, { user: !!options.user, changed });
    }

    tabs.forEach((t) => {
      t.tab.addEventListener("click", () => select(t.key, { user: true }));
    });
    opts.tablist.addEventListener("keydown", (event) => {
      const index = tabs.findIndex((t) => t.key === current);
      let next = -1;
      if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = tabs.length - 1;
      if (next < 0) return;
      event.preventDefault();
      select(tabs[next].key, { focus: true, user: true });
    });

    return { select, get current() { return current; } };
  }

  function emptyNote(el, text, cls) {
    const node = el("p", "wb-empty" + (cls ? " " + cls : ""), text);
    node.setAttribute("role", "status");
    return node;
  }

  /* ---- 工具 ---- */
  const LONG_DESCRIPTION = 90;

  function renderTools(container, payload, opts) {
    const { el } = opts;
    container.textContent = "";
    const tools = (payload && Array.isArray(payload.tools)) ? payload.tools : [];
    if (!tools.length) {
      container.appendChild(emptyNote(el, opts.emptyText || "这个会话没有可开关的工具"));
      return;
    }
    const off = tools.filter((t) => !t.enabled).length;
    const summary = el("p", "wb-panel-note",
      off ? "已在本会话停用 " + off + " 个工具；停用只拦截之后的调用，不中断正在运行的命令。"
        : "全部 " + tools.length + " 个工具可用。停用只拦截之后的调用，不改系统提示。");
    container.appendChild(summary);
    const list = el("ul", "wb-tool-list");
    tools.forEach((tool, index) => {
      const item = el("li", "wb-tool" + (tool.enabled ? "" : " is-off"));
      const head = el("div", "wb-tool-head");
      const names = el("div", "wb-tool-names");
      names.appendChild(el("span", "wb-tool-name", tool.display_name || tool.name));
      if (tool.display_name && tool.display_name !== tool.name) names.appendChild(el("code", "wb-tool-id", tool.name));
      head.appendChild(names);
      const sw = el("button", "wb-switch");
      sw.type = "button";
      sw.setAttribute("role", "switch");
      sw.setAttribute("aria-checked", String(!!tool.enabled));
      sw.setAttribute("aria-label", (tool.enabled ? "停用 " : "启用 ") + (tool.display_name || tool.name));
      sw.appendChild(el("span", "wb-switch-knob"));
      const pending = opts.pending && opts.pending.has(tool.name);
      sw.disabled = !!opts.readOnly || !!pending;
      if (pending) sw.classList.add("is-pending");
      sw.addEventListener("click", () => opts.onToggle(tool.name, !tool.enabled));
      head.appendChild(sw);
      item.appendChild(head);
      const text = String(tool.description || "").trim();
      if (text) {
        const desc = el("p", "wb-tool-desc", text);
        desc.id = "wbToolDesc" + index;
        const long = text.length > LONG_DESCRIPTION || text.includes("\n");
        const open = !!(opts.expanded && opts.expanded.has(tool.name));
        desc.classList.toggle("is-clamped", long && !open);
        desc.classList.toggle("is-open", long && open);
        item.appendChild(desc);
        if (long) {
          const more = el("button", "wb-tool-more", open ? "收起说明" : "展开说明");
          more.type = "button";
          more.setAttribute("aria-expanded", String(open));
          more.setAttribute("aria-controls", desc.id);
          more.addEventListener("click", () => {
            const next = more.getAttribute("aria-expanded") !== "true";
            more.setAttribute("aria-expanded", String(next));
            more.textContent = next ? "收起说明" : "展开说明";
            desc.classList.toggle("is-clamped", !next);
            desc.classList.toggle("is-open", next);
            if (opts.expanded) { if (next) opts.expanded.add(tool.name); else opts.expanded.delete(tool.name); }
          });
          item.appendChild(more);
        }
      }
      list.appendChild(item);
    });
    container.appendChild(list);
  }

  /* ---- 上下文字节 ---- */
  function renderContext(container, snapshot, opts) {
    const { el, formatBytes } = opts;
    container.textContent = "";
    if (!snapshot || !snapshot.available) {
      container.appendChild(emptyNote(el, "暂无快照：下一次模型请求后，这里会按类别列出发给模型的内容体积。"));
      return;
    }
    const total = Math.max(0, Number(snapshot.total_bytes) || 0);
    const head = el("div", "wb-ctx-total");
    head.appendChild(el("strong", null, formatBytes(total)));
    head.appendChild(el("span", null, "模型视图 · UTF-8 字节"));
    container.appendChild(head);
    const cats = (Array.isArray(snapshot.categories) ? snapshot.categories : [])
      .filter((c) => (Number(c.bytes) || 0) > 0)
      .sort((a, b) => (Number(b.bytes) || 0) - (Number(a.bytes) || 0));
    const list = el("ul", "wb-ctx-list");
    cats.forEach((cat) => {
      const bytes = Number(cat.bytes) || 0;
      const share = total ? bytes / total : 0;
      const row = el("li", "wb-ctx-row");
      row.dataset.key = cat.key || "";
      const line = el("div", "wb-ctx-line");
      line.appendChild(el("span", "wb-ctx-label", cat.label || cat.key));
      line.appendChild(el("span", "wb-ctx-bytes", formatBytes(bytes)));
      row.appendChild(line);
      const bar = el("div", "wb-ctx-bar");
      bar.setAttribute("aria-hidden", "true");
      const fill = el("span", "wb-ctx-fill");
      fill.style.width = (share * 100).toFixed(2) + "%";
      bar.appendChild(fill);
      row.appendChild(bar);
      row.appendChild(el("span", "wb-ctx-meta", (share * 100).toFixed(share < 0.1 ? 1 : 0) + "% · " + (Number(cat.count) || 0) + " 段"));
      row.setAttribute("aria-label", (cat.label || cat.key) + " " + formatBytes(bytes) + "，占 " + (share * 100).toFixed(1) + "%");
      list.appendChild(row);
    });
    if (!cats.length) list.appendChild(emptyNote(el, "快照中没有非空类别"));
    container.appendChild(list);
    const when = Number(snapshot.updated_at) ? new Date(Number(snapshot.updated_at) * 1000).toLocaleTimeString() : "";
    container.appendChild(el("p", "wb-panel-note",
      "按最近一次发给模型的规范视图统计字节数，不等于 token 或网络传输量；只统计体积，不展示推理原文。"
      + (when ? " 更新于 " + when + "。" : "")));
  }

  /* ---- 后台异步命令 ---- */
  function timeText(ts) {
    const n = Number(ts);
    if (!n) return "";
    return new Date(n * 1000).toLocaleTimeString();
  }

  function renderAsync(container, tasks, opts) {
    const { el } = opts;
    container.textContent = "";
    const list = Array.isArray(tasks) ? tasks.slice() : [];
    if (!list.length) {
      container.appendChild(emptyNote(el, "这个会话没有后台命令。Agent 用异步方式执行 Shell 命令时会出现在这里。"));
      return;
    }
    list.sort((a, b) => (Number(b.started_at) || 0) - (Number(a.started_at) || 0));
    const ul = el("ul", "wb-async-list");
    list.forEach((task) => {
      const running = task.status === "running";
      const li = el("li", "wb-async" + (running ? " is-running" : ""));
      const top = el("div", "wb-async-top");
      const status = el("span", "wb-async-status", running ? "运行中" : "已结束");
      top.appendChild(status);
      if (!running && task.exit_code !== null && task.exit_code !== undefined) {
        top.appendChild(el("span", "wb-async-exit" + (Number(task.exit_code) === 0 ? "" : " is-fail"), "退出码 " + task.exit_code));
      }
      top.appendChild(el("code", "wb-async-id", String(task.id || "")));
      li.appendChild(top);
      const cmd = el("code", "wb-async-cmd", String(task.cmd || ""));
      cmd.title = String(task.cmd || "");
      li.appendChild(cmd);
      const meta = [];
      if (task.cwd) meta.push(String(task.cwd));
      if (task.started_at) meta.push("开始 " + timeText(task.started_at));
      if (task.finished_at) meta.push("结束 " + timeText(task.finished_at));
      if (task.subagent_id) meta.push("子代理 " + task.subagent_id);
      if (meta.length) li.appendChild(el("span", "wb-async-meta", meta.join(" · ")));
      ul.appendChild(li);
    });
    container.appendChild(ul);
    container.appendChild(el("p", "wb-panel-note", "只读快照；需要终止或输入时，由 Agent 通过需要确认的工具完成。"));
  }

  /* ---- 计划任务 ---- */
  function scheduleTitle(task) {
    const t = task || {};
    const title = String(t.title || "").replace(/\s+/g, " ").trim();
    if (title) return title.length > 120 ? title.slice(0, 120) + "…" : title;
    const prompt = String(t.prompt || "").replace(/\s+/g, " ").trim();
    if (!prompt) return "（无标题）";
    return prompt.length > 40 ? prompt.slice(0, 40) + "…" : prompt;
  }

  function formatRemaining(seconds) {
    const total = Math.max(0, Math.ceil(Number(seconds) || 0));
    if (total < 60) return total + " 秒";
    const minutes = Math.floor(total / 60);
    if (minutes < 60) return minutes + " 分" + (total % 60 ? " " + (total % 60) + " 秒" : "");
    const hours = Math.floor(minutes / 60);
    if (hours < 48) return hours + " 小时" + (minutes % 60 ? " " + (minutes % 60) + " 分" : "");
    const days = Math.floor(hours / 24);
    return days + " 天" + (hours % 24 ? " " + (hours % 24) + " 小时" : "");
  }

  /* 纯本地倒计时：到点只显示「等待执行」，不去请求服务端。 */
  function countdown(nextRunAt, cycleStart, nowMs) {
    const next = Number(nextRunAt) * 1000;
    if (!Number.isFinite(next) || next <= 0) return { text: "", pct: 0, due: false, idle: true };
    const now = Number(nowMs) || Date.now();
    const remaining = next - now;
    if (remaining <= 0) return { text: "等待执行", pct: 100, due: true, idle: false };
    const start = Number(cycleStart) * 1000;
    const span = Math.max(1, next - (Number.isFinite(start) && start > 0 ? start : now));
    const pct = Math.max(0, Math.min(100, (1 - remaining / span) * 100));
    return { text: "距下次触发 " + formatRemaining(remaining / 1000), pct, due: false, idle: false };
  }

  const SCHEDULE_STATUS = {
    scheduled: "已排程", queued: "排队中", running: "执行中", waiting: "等待交互",
    failed: "上次失败", expired: "已过期", completed: "已完成", cancelled: "已取消",
  };

  /* rows: [{key, value: task}]；opts: { el, readOnly, onAction(taskId, action, card), expanded:Set } */
  function renderSchedule(container, rows, opts) {
    const { el } = opts;
    container.textContent = "";
    const list = Array.isArray(rows) ? rows : [];
    if (!list.length) {
      container.appendChild(emptyNote(el, "没有计划任务。Agent 创建计划任务后，进入本标签或点「刷新」即可看到。"));
      return;
    }
    const ul = el("ul", "wb-schedule-list");
    list.forEach((row, index) => {
      const task = row.value || {};
      const status = task.status || "scheduled";
      const li = el("li", "wb-schedule");
      li.dataset.taskId = row.key;
      const head = el("div", "wb-schedule-head");
      const title = el("strong", "wb-schedule-title", scheduleTitle(task));
      title.title = scheduleTitle(task);
      head.appendChild(title);
      head.appendChild(el("span", "wb-schedule-status is-" + status, SCHEDULE_STATUS[status] || status));
      li.appendChild(head);
      li.appendChild(el("span", "wb-schedule-meta", (task.recurring ? "循环" : "一次性") + " · " + (task.cron || "—")
        + (task.next_run_at ? " · " + new Date(Number(task.next_run_at) * 1000).toLocaleString() : "")));
      if (task.next_run_at) {
        const progress = el("div", "wb-schedule-progress");
        progress.setAttribute("role", "progressbar");
        progress.setAttribute("aria-valuemin", "0");
        progress.setAttribute("aria-valuemax", "100");
        progress.dataset.nextRun = String(task.next_run_at);
        progress.dataset.cycleStart = String(task.last_run_at || task.created_at || task.next_run_at);
        progress.appendChild(el("span", "wb-schedule-countdown", ""));
        const track = el("span", "wb-schedule-track");
        track.appendChild(el("span", "wb-schedule-fill"));
        progress.appendChild(track);
        li.appendChild(progress);
        updateCountdown(progress);
      }
      if (task.error) li.appendChild(el("span", "wb-schedule-error", String(task.error)));
      const prompt = String(task.prompt || "");
      if (prompt) {
        const open = !!(opts.expanded && opts.expanded.has(row.key));
        const toggle = el("button", "wb-schedule-more", open ? "收起完整指令" : "查看完整指令");
        toggle.type = "button";
        const body = el("pre", "wb-schedule-prompt", prompt);
        body.id = "wbSchedulePrompt" + index;
        body.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
        toggle.setAttribute("aria-controls", body.id);
        toggle.addEventListener("click", () => {
          const next = body.hidden;
          body.hidden = !next;
          toggle.setAttribute("aria-expanded", String(next));
          toggle.textContent = next ? "收起完整指令" : "查看完整指令";
          if (opts.expanded) { if (next) opts.expanded.add(row.key); else opts.expanded.delete(row.key); }
        });
        li.append(toggle, body);
      }
      const actions = el("div", "wb-schedule-actions");
      if (status === "scheduled" || status === "failed") {
        const trigger = el("button", "wb-mini-btn", "立即触发");
        trigger.type = "button";
        trigger.disabled = !!opts.readOnly;
        trigger.addEventListener("click", () => opts.onAction(row.key, "trigger", li));
        const cancel = el("button", "wb-mini-btn is-danger", "取消任务");
        cancel.type = "button";
        cancel.disabled = !!opts.readOnly;
        if (opts.readOnly) { trigger.title = cancel.title = "只读会话不能操作计划任务"; }
        cancel.addEventListener("click", () => opts.onAction(row.key, "cancel", li));
        actions.append(trigger, cancel);
      } else {
        actions.appendChild(el("span", "wb-schedule-hint", "当前状态不可操作"));
      }
      li.appendChild(actions);
      ul.appendChild(li);
    });
    container.appendChild(ul);
  }

  function updateCountdown(progress, nowMs) {
    const info = countdown(progress.dataset.nextRun, progress.dataset.cycleStart, nowMs);
    const label = progress.querySelector(".wb-schedule-countdown");
    const fill = progress.querySelector(".wb-schedule-fill");
    progress.classList.toggle("is-due", info.due);
    progress.setAttribute("aria-valuenow", String(Math.round(info.pct)));
    progress.setAttribute("aria-valuetext", info.text || "等待任务处理");
    if (label) label.textContent = info.text || "等待任务处理";
    if (fill) fill.style.width = info.pct + "%";
    return info;
  }

  /* ---- 待办（直接展示，不嵌套卡片） ---- */
  function todoItems(data) {
    return (Array.isArray(data) ? data : []).map((r) => Object.assign({ id: r.key }, r.value || {}));
  }

  function todoProgress(data) {
    const items = todoItems(data);
    const done = items.filter((it) => it.status === "completed" || it.status === "cancelled").length;
    return { done, total: items.length };
  }

  ns.rail = Object.freeze({
    createTabs, renderTools, renderContext, renderAsync, renderSchedule, updateCountdown,
    scheduleTitle, countdown, formatRemaining, todoItems, todoProgress, SCHEDULE_STATUS,
  });
})(typeof window !== "undefined" ? window : globalThis);
