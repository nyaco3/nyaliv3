/* ============================================================
   NyaWorkbench.edit —— 在原气泡里编辑用户消息
   打开 / 修改 / 取消都只改编辑器自己的 DOM：不碰 state.messages、不发请求。
   「确定」先展开确认区，写明会删除其后多少条记录、已执行的外部操作不会撤销；
   只有再点「确认发送」才回调 onSubmit（由调用方截断并提交）。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  /* 编辑第 index 条（user）消息的影响：其后的全部消息都会被截掉。 */
  function impact(messages, index) {
    const list = Array.isArray(messages) ? messages : [];
    const after = list.slice(Math.max(0, Number(index) + 1));
    const tools = new Map();
    const result = { removed: after.length, users: 0, replies: 0, toolCalls: 0, subagents: 0, tools: [] };
    after.forEach((m) => {
      if (!m) return;
      if (m.role === "user") result.users += 1;
      else if (m.role === "assistant") {
        result.replies += 1;
        (Array.isArray(m.tool_calls) ? m.tool_calls : []).forEach((call) => {
          const name = (call && call.function && call.function.name) || "tool";
          result.toolCalls += 1;
          tools.set(name, (tools.get(name) || 0) + 1);
        });
      } else if (m.role === "subagent") result.subagents += 1;
    });
    result.tools = Array.from(tools, ([name, count]) => ({ name, count }));
    return result;
  }

  /* 确认文案：如实写出截断范围与不可撤销的外部影响。displayName 把注册名换成展示名。 */
  function describe(info, displayName) {
    const name = typeof displayName === "function" ? displayName : (x) => x;
    const lines = [];
    if (!info || !info.removed) {
      lines.push("这是最后一条消息：确认后用修改后的内容重新生成回复。");
    } else {
      const parts = [];
      if (info.users) parts.push(info.users + " 条后续提问");
      if (info.replies) parts.push(info.replies + " 段回复");
      if (info.subagents) parts.push(info.subagents + " 个子代理记录");
      lines.push("确认后将删除这条消息之后的 " + info.removed + " 条记录"
        + (parts.length ? "（" + parts.join("、") + "）" : "") + "，并从这里重新生成。");
    }
    if (info && info.toolCalls) {
      const shown = info.tools.slice(0, 6).map((t) => name(t.name) + (t.count > 1 ? " ×" + t.count : ""));
      lines.push("其后已发生 " + info.toolCalls + " 次工具调用：" + shown.join("、")
        + (info.tools.length > 6 ? " 等" : "") + "。");
    }
    lines.push("已经执行的命令、文件改动、网络请求、计划任务等外部操作不会被撤销。");
    return lines;
  }

  /* opts: { el, inner, bubble, text, info, describeLines: string[], extras: [{key,label,checked}],
             onCancel(reason), onSubmit(text, flags): Promise<boolean> } */
  function createEditor(opts) {
    const { el, inner, bubble } = opts;
    const root = el("div", "user-edit");
    root.setAttribute("role", "group");
    root.setAttribute("aria-label", "编辑这条消息");
    const area = el("textarea", "user-edit-input");
    area.value = String(opts.text || "");
    area.rows = Math.min(10, Math.max(2, area.value.split("\n").length));
    area.setAttribute("aria-label", "修改消息内容");
    root.appendChild(area);

    const flags = {};
    if (Array.isArray(opts.extras) && opts.extras.length) {
      const extras = el("div", "user-edit-extras");
      opts.extras.forEach((extra) => {
        const label = el("label", "user-edit-extra");
        const box = el("input");
        box.type = "checkbox";
        box.checked = extra.checked !== false;
        flags[extra.key] = box.checked;
        box.addEventListener("change", () => { flags[extra.key] = box.checked; });
        label.append(box, el("span", null, extra.label));
        extras.appendChild(label);
      });
      root.appendChild(extras);
    }

    const confirmBox = el("div", "user-edit-confirm");
    confirmBox.hidden = true;
    confirmBox.setAttribute("role", "alert");
    (opts.describeLines || []).forEach((line) => confirmBox.appendChild(el("p", null, line)));
    root.appendChild(confirmBox);

    const status = el("p", "user-edit-status");
    status.setAttribute("role", "status");
    status.hidden = true;
    root.appendChild(status);

    const actions = el("div", "user-edit-actions");
    const cancelBtn = el("button", "user-edit-btn", "取消");
    cancelBtn.type = "button";
    const okBtn = el("button", "user-edit-btn is-primary", "确定");
    okBtn.type = "button";
    actions.append(cancelBtn, okBtn);
    root.appendChild(actions);

    let stage = "edit"; // edit → confirm → submitting → closed
    const hidden = [];

    function sync() {
      const empty = !area.value.trim();
      okBtn.disabled = stage === "submitting" || empty;
      cancelBtn.disabled = stage === "submitting";
      area.disabled = stage !== "edit";
      okBtn.textContent = stage === "edit" ? "确定" : "确认发送";
      cancelBtn.textContent = stage === "edit" ? "取消" : "返回修改";
      confirmBox.hidden = stage === "edit";
      root.classList.toggle("is-confirming", stage !== "edit");
    }

    function close(reason) {
      if (stage === "closed") return;
      stage = "closed";
      root.remove();
      hidden.forEach((node) => { node.hidden = false; });
      if (typeof opts.onCancel === "function" && reason !== "submitted") opts.onCancel(reason || "cancel");
    }

    async function submit() {
      if (stage !== "confirm") return;
      const text = area.value.trim();
      if (!text) return;
      stage = "submitting";
      status.hidden = true;
      sync();
      let accepted = false;
      try {
        accepted = await opts.onSubmit(text, Object.assign({}, flags));
      } catch (error) {
        accepted = false;
        status.textContent = (error && error.message) || "提交失败";
        status.hidden = false;
      }
      if (stage !== "submitting") return; // 期间已被外部关闭
      if (accepted) close("submitted");
      else { stage = "confirm"; sync(); }
    }

    okBtn.addEventListener("click", () => {
      if (stage === "edit") {
        if (!area.value.trim()) return;
        stage = "confirm";
        sync();
        okBtn.focus();
      } else if (stage === "confirm") {
        void submit();
      }
    });
    cancelBtn.addEventListener("click", () => {
      if (stage === "confirm") { stage = "edit"; sync(); area.focus(); return; }
      if (stage === "edit") close("cancel");
    });
    area.addEventListener("input", sync);
    root.addEventListener("keydown", (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        if (stage === "confirm") { stage = "edit"; sync(); area.focus(); }
        else if (stage === "edit") close("cancel");
        return;
      }
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && stage === "edit") {
        event.preventDefault();
        okBtn.click();
      }
    });

    // 原气泡与操作条暂时隐藏；关闭时原样恢复（不改动其内容）。
    [bubble, ...Array.from(inner.querySelectorAll(":scope > .user-actions, :scope > .user-meta"))].forEach((node) => {
      if (node && !node.hidden) { node.hidden = true; hidden.push(node); }
    });
    inner.insertBefore(root, bubble ? bubble.nextSibling : inner.firstChild);
    sync();

    return {
      root,
      close,
      focus() { area.focus(); area.setSelectionRange(area.value.length, area.value.length); },
      get stage() { return stage; },
      get value() { return area.value; },
      showError(message) {
        status.textContent = message || "";
        status.hidden = !message;
      },
    };
  }

  ns.edit = Object.freeze({ impact, describe, createEditor });
})(typeof window !== "undefined" ? window : globalThis);
