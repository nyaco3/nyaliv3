/* ============================================================
   NyaWorkbench.subagent —— 子代理卡片头：模型 / 强度与运行控制。
   POST /api/conversations/<cid>/subagents/<sid>/control
     {action:"stop"}、{action:"switch_model", model, effort?}、
     {action:"resume", resume_id} → {accepted:true, id, state}。
   停止和换模型只用于活跃卡片；继续需要服务端认可的中断检查点。
   ============================================================ */
(function (global) {
  "use strict";

  const ns = (global.NyaWorkbench = global.NyaWorkbench || {});

  const EFFORTS = Object.freeze(["low", "medium", "high", "xhigh", "max"]);
  function refreshEffortLabels(root, effortName) {
    root.querySelectorAll(".subagent-effort").forEach((chip) => {
      const key = chip.dataset.effort;
      if (!key) return;
      chip.textContent = effortName(key, true);
      chip.title = "子代理推理强度：" + effortName(key);
    });
    root.querySelectorAll(".subagent-switch-effort").forEach((select) => {
      Array.from(select.options).forEach((option) => {
        if (option.value) option.textContent = effortName(option.value);
      });
    });
    root.querySelectorAll(".subagent-status-effort").forEach((node) => {
      node.textContent = " · " + effortName(node.dataset.effort);
    });
  }

  function controlUrl(cid, sid) {
    return "/api/conversations/" + encodeURIComponent(cid) + "/subagents/" + encodeURIComponent(sid) + "/control";
  }

  /* 把 HTTP 结果翻译成如实的界面文案。 */
  function describeControlResult(action, status, data) {
    const verb = { stop: "停止", switch_model: "切换模型", resume: "继续" }[action];
    const detail = data && (data.error || data.message);
    if (status >= 200 && status < 300 && data && data.accepted) {
      const stateText = data.state ? "（" + data.state + "）" : "";
      return {
        ok: true,
        text: action === "resume" ? "已提交继续子代理的请求"
          : action === "stop" ? "已请求停止" + stateText + "，等待子代理在安全边界收尾"
          : "已请求切换模型" + stateText + "，将在下一个安全边界生效",
      };
    }
    if (status >= 200 && status < 300) return { ok: false, text: verb + "未被接受：服务端没有确认" };
    if (status === 404 || status === 405 || status === 501) {
      return { ok: false, text: "后端暂未提供子代理控制接口（HTTP " + status + "），" + verb + "未执行" };
    }
    if (status === 409) return { ok: false, text: (detail || "子代理不在可" + verb + "的状态") + "（HTTP 409）" };
    return { ok: false, text: verb + "失败：" + (detail || "HTTP " + status) };
  }

  async function sendControl(fetchFn, cid, sid, body) {
    let resp;
    try {
      resp = await fetchFn(controlUrl(cid, sid), {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
    } catch (error) {
      return { ok: false, status: 0, text: "请求结果待确认：" + ((error && error.message) || "网络错误") };
    }
    let data = null;
    try { data = await resp.json(); } catch (_) { /* 非 JSON 错误体 */ }
    return { ...describeControlResult(body.action, resp.status, data), status: resp.status };
  }

  /* opts: { el, head (卡片头), modelName(id), models(), effortName(key, chip),
             canControl(): {ok, reason}, canResume(): {ok, resumeId, reason}, send(body) } */
  function createHeader(opts) {
    const { el, head } = opts;
    const modelChip = el("span", "subagent-model");
    modelChip.hidden = true;
    const effortChip = el("span", "subagent-effort");
    effortChip.hidden = true;
    const menuBtn = el("button", "subagent-menu-btn", "⋯");
    menuBtn.type = "button";
    menuBtn.setAttribute("aria-haspopup", "menu");
    menuBtn.setAttribute("aria-expanded", "false");
    menuBtn.setAttribute("aria-label", "子代理操作：停止或切换模型");
    const status = el("div", "subagent-control-status");
    status.setAttribute("role", "status");
    status.hidden = true;
    const resumeBtn = el("button", "wb-mini-btn subagent-resume", "继续子代理");
    resumeBtn.type = "button";
    resumeBtn.hidden = true;

    const menu = el("div", "subagent-menu");
    menu.setAttribute("role", "menu");
    menu.hidden = true;
    const stopItem = el("button", "subagent-menu-item is-danger", "停止子代理");
    stopItem.type = "button";
    stopItem.setAttribute("role", "menuitem");
    const switchItem = el("button", "subagent-menu-item", "切换模型…");
    switchItem.type = "button";
    switchItem.setAttribute("role", "menuitem");
    menu.append(stopItem, switchItem);

    const form = el("form", "subagent-switch");
    form.hidden = true;
    const modelSel = el("select", "subagent-switch-model");
    modelSel.setAttribute("aria-label", "子代理新模型");
    const effortSel = el("select", "subagent-switch-effort");
    effortSel.setAttribute("aria-label", "子代理推理强度");
    const apply = el("button", "wb-mini-btn is-primary", "应用");
    apply.type = "submit";
    const cancel = el("button", "wb-mini-btn", "取消");
    cancel.type = "button";
    form.append(modelSel, effortSel, apply, cancel);

    let model = "";
    let effort = "";
    let active = true;
    let busy = false;

    function fillSelects() {
      modelSel.textContent = "";
      const groups = new Map();
      (opts.models() || []).forEach((m) => {
        const key = m.source_name || m.provider || "模型";
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(m);
      });
      groups.forEach((items, name) => {
        const group = global.document.createElement("optgroup");
        group.label = name;
        items.forEach((m) => {
          const option = el("option", null, (m.display_name || m.id) + (m.id === model ? "（当前）" : ""));
          option.value = m.id;
          group.appendChild(option);
        });
        modelSel.appendChild(group);
      });
      modelSel.value = model;
      effortSel.textContent = "";
      const keep = el("option", null, "保持当前强度");
      keep.value = "";
      effortSel.appendChild(keep);
      EFFORTS.forEach((key) => {
        const option = el("option", null, opts.effortName(key));
        option.value = key;
        effortSel.appendChild(option);
      });
      effortSel.value = EFFORTS.includes(effort) ? effort : "";
    }

    function setStatus(text, isError, effortKey) {
      status.textContent = text || "";
      if (effortKey) {
        const label = el("span", "subagent-status-effort", " · " + opts.effortName(effortKey));
        label.dataset.effort = effortKey;
        status.appendChild(label);
      }
      status.hidden = !text;
      status.classList.toggle("is-error", !!isError);
    }

    function outside(event) {
      if (!menu.contains(event.target) && event.target !== menuBtn) closeMenu();
    }

    function closeMenu() {
      menu.hidden = true;
      menuBtn.setAttribute("aria-expanded", "false");
      global.document.removeEventListener("click", outside);
    }

    function sync() {
      const gate = opts.canControl();
      const enabled = active && !busy && gate.ok;
      menuBtn.disabled = !enabled;
      menuBtn.title = enabled ? "停止或切换模型" : (gate.reason || (active ? "处理中" : "子代理已结束"));
      if (!enabled) { closeMenu(); form.hidden = true; }
      const resume = opts.canResume();
      resumeBtn.hidden = !resume.resumeId;
      resumeBtn.disabled = busy || !resume.ok;
      resumeBtn.title = resume.reason || "从中断前的进展继续此子代理";
    }

    async function run(body) {
      busy = true;
      sync();
      setStatus(body.action === "resume" ? "正在请求继续…"
        : body.action === "stop" ? "正在请求停止…" : "正在请求切换模型…", false);
      const result = await opts.send(body);
      busy = false;
      setStatus(result.text, !result.ok);
      sync();
      return result;
    }

    menuBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      if (menuBtn.disabled) return;
      if (!menu.hidden) { closeMenu(); return; }
      menu.hidden = false;
      menuBtn.setAttribute("aria-expanded", "true");
      global.document.addEventListener("click", outside);
      stopItem.focus();
    });
    menu.addEventListener("keydown", (event) => {
      if (event.key === "Escape") { event.preventDefault(); closeMenu(); menuBtn.focus(); }
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        (global.document.activeElement === stopItem ? switchItem : stopItem).focus();
      }
    });
    resumeBtn.addEventListener("click", () => {
      const gate = opts.canResume();
      if (!busy && gate.ok && gate.resumeId) void run({ action: "resume", resume_id: gate.resumeId });
    });
    stopItem.addEventListener("click", () => { closeMenu(); void run({ action: "stop" }); });
    switchItem.addEventListener("click", () => {
      closeMenu();
      fillSelects();
      form.hidden = false;
      modelSel.focus();
    });
    cancel.addEventListener("click", () => { form.hidden = true; menuBtn.focus(); });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!modelSel.value) return;
      const body = { action: "switch_model", model: modelSel.value };
      if (effortSel.value) body.effort = effortSel.value;
      form.hidden = true;
      void run(body);
    });

    const toggle = head.querySelector(".subagent-toggle");
    const cost = head.querySelector(".subagent-cost");
    head.insertBefore(modelChip, cost || toggle || null);
    head.insertBefore(effortChip, cost || toggle || null);
    const menuWrap = el("span", "subagent-menu-wrap");
    menuWrap.append(menuBtn, menu);
    head.insertBefore(resumeBtn, toggle || null);
    head.insertBefore(menuWrap, toggle || null);

    return {
      status,
      form,
      update(info) {
        if (info && info.model) {
          model = String(info.model);
          modelChip.textContent = opts.modelName(model);
          modelChip.title = "子代理模型：" + model;
          modelChip.hidden = false;
        }
        if (info && info.effort) {
          effort = String(info.effort);
          effortChip.dataset.effort = effort;
          effortChip.textContent = opts.effortName(effort, true);
          effortChip.title = "子代理推理强度：" + opts.effortName(effort);
          effortChip.hidden = false;
        }
      },
      setActive(flag) { active = !!flag; sync(); },
      refresh: sync,
      setStatus,
    };
  }

  ns.subagent = Object.freeze({ EFFORTS, controlUrl, describeControlResult, sendControl, createHeader, refreshEffortLabels });
})(typeof window !== "undefined" ? window : globalThis);
